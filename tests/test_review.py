"""Offline tests: letter limits, screening answers, and approving from the Slack link."""
import json
import os
import sqlite3
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_flow  # noqa: E402  (temp DB, fake SDK, shared helpers)
from test_flow import FILTERS, GOOD, job  # noqa: E402

import applier  # noqa: E402
import config  # noqa: E402
import cover_letter  # noqa: E402
import db  # noqa: E402
import events  # noqa: E402
import pipeline  # noqa: E402
import screening  # noqa: E402

URL = "https://www.loom.com/share/" + "a" * 32
VIDEOS = {**FILTERS, "looms": {"outreach": {"url": URL, "shows": "s", "good_for": "g"}}}
OPEN_Q = [{"question": "How many years with n8n?", "answer": "", "needs": "years with n8n"}]


class TestDraftLimits(unittest.TestCase):
    def draft(self, *replies, questions=()):
        """Each reply is what the model says on that attempt. Returns (result, requests)."""
        base = {"apply": True, "estimated_weeks": 1, "cover_letter": "Short letter.\n\nSarvesh",
                "loom": "outreach", "loom_line": "Hi Sam, cold lists go stale fast. Here's how we handled it"}
        resp = mock.Mock()
        resp.json.side_effect = [
            {"content": [{"type": "text", "text": json.dumps({**base, **r})}]} for r in replies]
        with mock.patch.object(config, "ANTHROPIC_API_KEY", "k"), \
                mock.patch("cover_letter.requests.post", return_value=resp) as post:
            result = cover_letter.draft({**job("1", hourly=(40, 60)), "screening_questions": list(questions)}, VIDEOS)
        return result, [c.kwargs["json"] for c in post.call_args_list]

    def test_good_letter_goes_straight_through(self):
        result, calls = self.draft({})
        self.assertEqual(len(calls), 1)
        self.assertIn(URL, result["cover_letter"][:180])
        self.assertLessEqual(len(result["cover_letter"]), 700)
        self.assertEqual((result["notes"], result["answers"]), ([], []))

    def test_long_letter_is_sent_back_and_fixed(self):
        result, calls = self.draft({"cover_letter": "word " * 200}, {})
        self.assertEqual(len(calls), 2)
        self.assertIn("the limit is 700", calls[1]["messages"][-1]["content"])
        self.assertEqual(result["notes"], [])

    def test_letter_still_too_long_is_flagged(self):
        result, calls = self.draft(*[{"cover_letter": "word " * 200}] * 3)
        self.assertEqual(len(calls), 3)
        self.assertIn("the limit is 700", result["notes"][0])

    def test_long_dashes_never_go_out(self):
        result, _ = self.draft({"cover_letter": "Leads go cold — fast. Pages 3–5 – the rest"})
        self.assertTrue(result["cover_letter"].endswith("Leads go cold, fast. Pages 3–5, the rest"))

    def test_template_phrases_are_sent_back(self):
        result, calls = self.draft({"cover_letter": "I\u2019d love to streamline this. Top Rated on Upwork."}, {})
        self.assertIn("i'd love to, streamlin, top rated", calls[1]["messages"][-1]["content"])
        self.assertEqual(result["notes"], [])
        _, calls = self.draft({"loom_line": "I can do this"}, {})
        self.assertIn("starts with 'I'", calls[1]["messages"][-1]["content"])
        _, calls = self.draft({"loom_line": "It\u2019s doable"})
        self.assertEqual(len(calls), 1)
        _, calls = self.draft({"loom": None}, {})
        self.assertIn("No video was chosen", calls[1]["messages"][-1]["content"])

    def test_arrows_never_go_out(self):
        result, _ = self.draft({"cover_letter": "Lead $\\rightarrow$ call \u2192 deal -> done"})
        self.assertTrue(result["cover_letter"].endswith("Lead, call, deal, done"))

    def test_screening_answers_match_upworks_questions(self):
        result, calls = self.draft(
            {"screening_answers": [{"question": "reworded", "answer": "We'd start with the list.", "needs": ""},
                                   {"answer": "About five years", "needs": "years with n8n"}]},
            questions=["How would you start?", "Years with n8n?", "Anything else?"])
        self.assertIn("Years with n8n?", calls[0]["messages"][0]["content"])
        self.assertEqual(result["answers"], [
            {"question": "How would you start?", "answer": "We'd start with the list.", "needs": ""},
            {"question": "Years with n8n?", "answer": "", "needs": "years with n8n"},      # a guess is dropped
            {"question": "Anything else?", "answer": "", "needs": "Anything else?"}])      # so is a skipped one
        self.assertIn("Needs your answer: years with n8n", result["notes"][0])

    def test_questions_in_the_post_are_answered_under_the_letter(self):
        result, _ = self.draft({"post_answers": [
            {"question": "Your process?", "answer": "Map it, build it, test it.", "needs": ""},
            {"question": "Time zone?", "answer": "", "needs": "your [working] hours"}]})
        self.assertIn("Your process?\nMap it, build it, test it.", result["cover_letter"])
        self.assertIn("[NEEDS YOUR ANSWER: your [working) hours]", result["cover_letter"])

    def test_wordy_answer_is_sent_back(self):
        _, calls = self.draft({"screening_answers": [{"answer": "w " * 101}]},
                              {"screening_answers": [{"answer": "Short."}]}, questions=["Why you?"])
        self.assertIn("101 words", calls[1]["messages"][-1]["content"])


class TestScreeningLookup(unittest.TestCase):
    def test_order_and_failures(self):
        reply = {"data": {"marketplaceJobPosting": {"contractorSelection": {"proposalRequirement": {
            "screeningQuestions": [{"question": "B?", "sequenceNumber": 2}, {"question": "A?", "sequenceNumber": 1}]}}}}}
        with mock.patch("screening.execute_graphql", return_value=reply):
            self.assertEqual(screening.fetch("1"), ["A?", "B?"])
        with mock.patch("screening.execute_graphql", return_value={"errors": [{"message": "no"}]}):
            self.assertIsNone(screening.fetch("1"))
        with mock.patch("screening.execute_graphql", side_effect=RuntimeError("down")):
            self.assertIsNone(screening.fetch("1"))
        self.assertEqual(screening.parse({"data": {"marketplaceJobPosting": None}}), [])


class TestReview(test_flow.Base):
    def setUp(self):
        super().setUp()
        config.AUTO_APPLY_ENABLED = False
        for p in (mock.patch.object(config, "PUBLIC_URL", "https://bot.test"),
                  mock.patch("config.load_filters", return_value=FILTERS)):
            p.start()
            self.addCleanup(p.stop)

    def add(self, jid="a", **draft):
        with mock.patch("cover_letter.draft", return_value={**GOOD, **draft}):
            pipeline.process_jobs([job(jid, amount=1000)], FILTERS)
        return events.review_url(jid).removeprefix("https://bot.test")

    def test_slack_message_carries_the_link_where_n8n_shows_it(self):
        path = self.add()
        self.assertEqual(self.events(), ["dry_run"])
        self.assertTrue(self.sent[0]["description"].startswith(f"👉 Approve, edit or skip: https://bot.test{path}\n"))

    def test_opening_the_link_sends_nothing(self):
        r = self.client.get(self.add())
        self.assertEqual(r.status_code, 200)
        self.assertIn("Approve and send", r.text)
        self.assertEqual(self.applied, [])
        self.assertEqual(db.get_application("a")["status"], "pending")

    def test_wrong_or_borrowed_token_is_refused(self):
        a, b = self.add("a"), self.add("b")
        for path in ("/review/a/nope", "/review/b/" + a.rsplit("/", 1)[1], "/review/a/é"):
            self.assertEqual(self.client.post(path, data={"action": "apply", "letter": "x"}).status_code, 404)
        self.assertEqual(self.applied, [])
        self.assertNotEqual(a, b)

    def test_approve_sends_the_edited_letter_once(self):
        path = self.add()
        r = self.client.post(path, data={"action": "apply", "letter": "Edited\r\nletter"})
        self.assertIn("Applied (proposal P-a)", r.text)
        self.assertEqual(db.get_application("a")["letter"], "Edited\nletter")
        self.assertEqual((self.events()[-1], self.sent[-1]["mode"]), ("applied", "approval"))
        self.client.post(path, data={"action": "apply", "letter": "again"})
        self.assertEqual(self.applied, ["a"])

    def test_save_and_skip_send_nothing(self):
        path = self.add()
        self.client.post(path, data={"action": "save", "letter": "Saved"})
        self.assertEqual(db.get_application("a")["letter"], "Saved")
        self.client.post(path, data={"action": "skip"})
        self.assertEqual(db.get_application("a")["status"], "skipped")
        self.assertEqual(self.applied, [])

    def test_unanswered_question_blocks_sending_until_answered(self):
        config.AUTO_APPLY_ENABLED = True      # even then, doubt means ask
        path = self.add(answers=OPEN_Q, notes=["Needs your answer: years with n8n"])
        self.assertEqual(self.events(), ["needs_approval"])
        self.assertIn("years with n8n", self.sent[0]["error"])
        self.assertIn("(needs your answer)", self.sent[0]["cover_letter"])
        r = self.client.post(path, data={"action": "apply", "letter": "L", "answer_0": ""})
        self.assertIn("still needs your answer", r.text)
        self.assertEqual(self.applied, [])
        self.client.post(path, data={"action": "apply", "letter": "L", "answer_0": "Four years."})
        self.assertEqual(self.applied, ["a"])
        app = db.get_application("a")
        sent = [{"question": "How many years with n8n?", "answer": "Four years."}]
        self.assertEqual(applier.build_input(app, job("a", amount=1000), FILTERS)["questions"], sent)
        self.assertEqual(applier.build_mcp_params(app, job("a", amount=1000), FILTERS)["answers"], sent)

    def test_gap_in_the_letter_blocks_sending(self):
        self.add(cover_letter="Hi\n\nTime zone?\n[NEEDS YOUR ANSWER: your hours]")
        result = pipeline.apply_application("a", FILTERS)
        self.assertEqual((result["ok"], self.applied), (False, []))
        self.assertIn("your hours", result["message"])

    def test_job_text_is_escaped(self):
        with mock.patch("cover_letter.draft", return_value=dict(GOOD)):
            pipeline.process_jobs([job("x", amount=1000, title="<script>alert(1)</script>")], FILTERS)
        page = self.client.get(events.review_url("x").removeprefix("https://bot.test")).text
        self.assertNotIn("<script>alert(1)", page)

    def test_link_after_a_restart_explains_itself(self):
        path = events.review_url("gone").removeprefix("https://bot.test")
        r = self.client.get(path)
        self.assertEqual(r.status_code, 404)
        self.assertIn("probably restarted", r.text)

    def test_no_link_without_https_or_secret(self):
        with mock.patch.object(config, "PUBLIC_URL", ""):
            self.assertIsNone(events.review_url("a"))
        with mock.patch.object(config, "BOT_API_SECRET", ""):
            self.assertIsNone(events.review_url("a"))
            self.assertEqual(self.client.get("/review/a/x").status_code, 404)

    def test_older_database_gets_the_new_column(self):
        os.path.exists(config.DB_FILE) and os.remove(config.DB_FILE)
        conn = sqlite3.connect(config.DB_FILE)
        conn.execute("CREATE TABLE applications (job_id TEXT PRIMARY KEY, status TEXT, mode TEXT, title TEXT, "
                     "job_json TEXT, letter TEXT, bid REAL, error TEXT, created_at TEXT, applied_at TEXT)")
        conn.close()
        db.add_application("a", "auto", "t", {}, "L", 1)
        db.update_application("a", answers="[]")
        self.assertEqual(db.answers_of(db.get_application("a")), [])


if __name__ == "__main__":
    unittest.main()
