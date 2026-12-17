"""Offline tests: letters you ask for are always written, and the bot learns from your changes."""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_flow import GOOD, FILTERS, job  # noqa: E402
from test_portal import NOW, PortalBase, found  # noqa: E402

import account  # noqa: E402
import config  # noqa: E402
import cover_letter  # noqa: E402
import db  # noqa: E402
import memory  # noqa: E402
import pipeline  # noqa: E402

REAL_DRAFT = cover_letter.draft


def reply(**kw):
    return json.dumps({"apply": True, "skip_reason": "", "estimated_weeks": 1, "cover_letter": "Letter.", **kw})


class MemoryBase(PortalBase):
    def setUp(self):
        super().setUp()
        conn = db._connect()
        conn.execute("DELETE FROM memory")
        conn.commit()
        conn.close()
        p = mock.patch.object(config, "ANTHROPIC_API_KEY", "test")
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(lambda: self.assertFalse(memory.is_learning()))

    def model(self, *changes):
        return mock.patch("cover_letter._ask", return_value=json.dumps({"changes": list(changes)}))

    def went_out(self, jid, letter, draft=None, at=NOW, answers=()):
        """A job whose letter went out, as the bot drafted it or as you changed it."""
        if draft is not None:
            db.save_draft(job(jid, amount=900), draft, 900, [], None)
            db.update_application(jid, letter=letter, status="applied", applied_at=at, answers=json.dumps(list(answers)))
        else:
            db.save_proposals([{"proposal_id": f"p{jid}", "job_id": jid, "title": f"Job {jid}", "status": "Accepted",
                                "letter": letter, "sent_at": at}])

    def texts(self, state="on"):
        return [n["text"] for n in db.notes(state)]


class TestRequestedLetters(MemoryBase):
    def write(self, *replies, **j):
        with mock.patch("cover_letter.draft", REAL_DRAFT), mock.patch("cover_letter._ask", side_effect=replies) as ask, \
                mock.patch("applied_jobs.similar_applied", return_value=None):
            pipeline.draft_on_request(job("7", **{"amount": 1500, **j}), FILTERS)
        return ask

    def test_a_refusal_is_not_taken_for_an_answer(self):
        ask = self.write(reply(apply=False, skip_reason="VA work", cover_letter=""), reply(skip_reason="It's mostly VA work."))
        self.assertEqual(ask.call_count, 2)
        self.assertIn("ALWAYS write the letter", ask.call_args[0][0])
        self.assertIn("cover_letter is empty", ask.call_args[0][1][-1]["content"])
        app = db.get_application("7")
        self.assertEqual((app["letter"], app["status"]), ("Letter.", "pending"))
        self.assertEqual(app["error"], "Check before you send: It's mostly VA work.")

    def test_a_letter_the_model_would_not_send_is_kept(self):
        self.write(reply(apply=False, skip_reason="Too small", estimated_weeks=6))
        app = db.get_application("7")
        self.assertEqual(app["letter"], "Letter.")
        self.assertIn("Too small. The scope needs ~6 weeks but $1,500 buys 1", app["error"])

    def test_no_letter_at_all_is_an_error_not_an_empty_box(self):
        with self.assertRaisesRegex(RuntimeError, "left it empty three times"):
            self.write(*[reply(cover_letter="")] * 3)
        self.assertIsNone(db.get_application("7"))

    def test_jobs_the_bot_finds_are_still_judged(self):
        with mock.patch("cover_letter._ask", return_value=reply(apply=False, skip_reason="VA work", cover_letter="")) as ask:
            result = REAL_DRAFT(job("8", amount=1500), FILTERS)
        self.assertEqual((result["apply"], ask.call_count), (False, 1))
        self.assertIn("Set apply=false if", ask.call_args[0][0])
        self.assertNotIn("{decide}", ask.call_args[0][0])

    def test_a_pasted_job_gets_its_letter_right_away(self):
        self.store(found("2130000000000000001", fixed=100))
        link = {"link": "https://www.upwork.com/jobs/~022130000000000000001"}
        with mock.patch("portal._start_letter") as start:
            self.web.post("/jobs/add", data=link)
            self.assertEqual(start.call_count, 1)
            db.save_draft(found("2130000000000000001"), "Mine", 100, [], None)
            self.web.post("/jobs/add", data=link)
            self.assertEqual(start.call_count, 1)       # never over a letter that is there


class TestApi(MemoryBase):
    def ask(self, *replies):
        with mock.patch("cover_letter.requests.post", side_effect=replies) as post, mock.patch("cover_letter.time.sleep"):
            return cover_letter._ask("s", []), post

    @staticmethod
    def http(code, body):
        return mock.Mock(status_code=code, ok=code < 400, json=lambda: body, text=str(body))

    def test_leaves_room_for_thinking_and_retries_when_busy(self):
        good = self.http(200, {"stop_reason": "end_turn", "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": "hi"}]})
        text, post = self.ask(self.http(529, {}), good)
        self.assertEqual((text, post.call_count), ("hi", 2))
        self.assertGreaterEqual(post.call_args[1]["json"]["max_tokens"], 16000)

    def test_says_what_went_wrong(self):
        with self.assertRaisesRegex(RuntimeError, "credit balance is too low"):
            self.ask(self.http(400, {"error": {"message": "Your credit balance is too low"}}))
        with self.assertRaisesRegex(RuntimeError, "cut off"):
            self.ask(self.http(200, {"stop_reason": "max_tokens", "content": []}))


class TestLearning(MemoryBase):
    ADD = {"do": "add", "kind": "project", "text": "A booking bot for a dental group that cut no-shows by 30%.",
           "from": "T1", "quote": "cut no-shows by 30%", "check": ""}

    def test_learns_from_an_edit_and_uses_it_in_the_next_letter(self):
        self.went_out("1", "We built a booking bot for a dental group, it cut no-shows by 30%.", draft="We build bots.")
        with self.model(self.ADD) as ask:
            memory.learn()
        told = ask.call_args[0][1][0]["content"]
        self.assertIn('"bot_draft": "We build bots."', told)
        self.assertIn('"sort": "edited"', told)
        self.assertEqual(self.texts(), [self.ADD["text"]])
        self.assertEqual(db.notes()[0]["source"]["job_id"], "1")
        self.assertIn(self.ADD["text"], cover_letter._context())
        self.assertEqual(memory.status()["last"]["new"], 1)

    def test_each_letter_is_read_once_until_it_changes(self):
        self.went_out("1", "Mine", draft="Bot's")
        with self.model() as ask:
            memory.learn()
            memory.learn()
            self.assertEqual(ask.call_count, 1)
            db.update_application("1", letter="Mine, changed")
            memory.learn()
            self.assertEqual(ask.call_count, 2)

    def test_a_letter_sent_as_drafted_teaches_nothing(self):
        self.went_out("1", "Same  letter,\nit’s", draft="Same letter, it's")
        with self.model() as ask:
            memory.learn()
        ask.assert_not_called()

    def test_upworks_copy_counts_when_you_sent_it_there_yourself(self):
        db.save_draft(job("1", amount=900), "Bot's", 900, [], None)       # never sent from the portal
        self.went_out("1", "What I really sent")
        with self.model() as ask:
            memory.learn()
        told = ask.call_args[0][1][0]["content"]
        self.assertIn("What I really sent", told)
        self.assertIn('"sort": "edited"', told)

    def test_answers_you_filled_in_are_learned_too(self):
        self.went_out("1", "Letter", draft="Letter", answers=[{"question": "Years with n8n?", "answer": "5 years", "needs": ""}])
        with self.model({**self.ADD, "kind": "fact", "text": "5 years with n8n.", "quote": "5 years"}):
            memory.learn()
        self.assertEqual(self.texts(), ["5 years with n8n."])

    def test_anything_not_backed_by_your_text_waits_for_you(self):
        self.went_out("1", "We built a booking bot, it cut no-shows by 30%.", draft="x")
        with self.model({**self.ADD, "text": "It cut no-shows by 45%."},                      # wrong number
                        {**self.ADD, "text": "We also do mobile apps.", "quote": "mobile apps"},   # made up
                        {**self.ADD, "text": "A booking bot.", "check": "The guide says not to claim it"}):
            memory.learn()
        self.assertEqual(self.texts(), [])
        self.assertEqual(len(self.texts("check")), 3)
        self.assertNotIn("booking", cover_letter._context())

    def test_a_note_can_combine_two_letters(self):
        self.went_out("1", "A booking bot for a dental group.", at="2026-01-01T00:00:00+00:00")
        self.went_out("2", "That booking bot cut no-shows by 30%.", at="2026-01-02T00:00:00+00:00")
        with self.model({**self.ADD, "quote": "booking bot"}):
            memory.learn()
        self.assertEqual(self.texts(), [self.ADD["text"]])

    def test_links_unknown_texts_and_style_from_unedited_letters_are_dropped(self):
        self.went_out("1", "Letter with https://x.test and words. Speak soon,\nSarvesh")
        with self.model({**self.ADD, "text": "See https://x.test", "quote": "words"},
                        {**self.ADD, "from": "T9", "quote": "words"}, {**self.ADD, "kind": "style", "quote": "words"},
                        "nonsense", {"do": "update", "id": "nope", "text": "x", "from": "T1", "quote": "words"}):
            memory.learn()
        self.assertEqual(db.notes(), [])

    def test_style_comes_from_letters_you_wrote_but_not_from_the_bots(self):
        style = {"do": "add", "kind": "style", "text": "Write in lower case.", "quote": "hi there", "check": ""}
        self.went_out("1", "hi there, top rated plus.", at="2026-01-01T00:00:00+00:00")
        db.save_draft(job("2", amount=900), "hi there", 900, [], None)
        db.update_application("2", draft=None, status="applied", applied_at="2026-01-02T00:00:00+00:00")   # an older one
        with self.model({**style, "from": "T2", "text": "Says hi there."}, {**style, "from": "T1"}) as ask:
            memory.learn()
        told = ask.call_args[0][1][0]["content"]
        self.assertIn('"sort": "own"', told)
        self.assertIn('"sort": "sent"', told)
        self.assertEqual(self.texts(), ["Write in lower case."])

    def test_your_own_notes_and_removed_ones_are_left_alone(self):
        yours, gone, its = (db.add_note("fact", t) for t in ("Yours", "Gone", "Its"))
        db.update_note(yours, yours=1)
        db.update_note(gone, state="off", yours=1)
        self.went_out("1", "words", draft="x")
        base = {"from": "T1", "quote": "words", "check": ""}
        with self.model({"do": "remove", "id": yours}, {"do": "update", "id": yours, "text": "Changed", **base},
                        {"do": "remove", "id": gone}, {"do": "add", "kind": "fact", "text": "gone", **base},
                        {"do": "update", "id": its, "text": "Better", **base}):
            memory.learn()
        self.assertEqual(sorted(self.texts()), ["Better", "Yours"])
        self.assertEqual(self.texts("off"), ["Gone"])

    def test_a_note_that_waits_for_you_is_not_approved_by_an_update(self):
        note = db.add_note("fact", "Doubtful", "check", why="says who")
        self.went_out("1", "words", draft="x")
        with self.model({"do": "update", "id": note, "text": "Still doubtful", "from": "T1", "quote": "words", "check": ""}):
            memory.learn()
        self.assertEqual((self.texts(), self.texts("check")), ([], ["Still doubtful"]))

    def test_a_failure_is_shown_and_nothing_is_lost(self):
        self.went_out("1", "Mine", draft="Bot's")
        memory.teach("We know Airtable.")
        with mock.patch("cover_letter._ask", side_effect=RuntimeError("Anthropic refused")):
            memory.learn()
        self.assertIn("Anthropic refused", self.web.get("/memory").get_data(as_text=True))
        self.assertEqual(len(memory._waiting()), 2)

    def test_runs_by_itself_only_now_and_then(self):
        with mock.patch("memory.learn") as learn:
            memory.learn_if_due()
            memory._save(checked_at=memory._now())
            memory.learn_if_due()
            self.assertEqual(learn.call_count, 1)
            memory._save(checked_at="2020-01-01T00:00:00+00:00")
            memory.learn_if_due()
            self.assertEqual(learn.call_count, 2)


class TestAnswersFromUpwork(MemoryBase):
    NODE = {"id": "9", "proposalCoverLetter": "Mine", "marketplaceJobPosting": {"id": "1", "content": {"title": "T"}},
            "questionsAnswers": [{"question": "Live system?", "answer": "A client database, used daily."}]}

    def sync(self, execute):
        with mock.patch.object(account, "_answers_refused", False), mock.patch("account.get_client"), \
                mock.patch("account.execute_graphql", side_effect=execute) as ask:
            return account.sync_proposals(), ask

    def test_are_copied_and_learned_from(self):
        page = {"data": {"vendorProposals": {"edges": [{"node": self.NODE}], "pageInfo": {}}}}
        self.assertIsNone(self.sync(lambda *a: page)[0])
        with self.model() as ask:
            memory.learn()
        self.assertIn("A client database, used daily.", ask.call_args[0][1][0]["content"])

    def test_the_rest_still_loads_if_upwork_refuses_them(self):
        node = {k: v for k, v in self.NODE.items() if k != "questionsAnswers"}

        def execute(client, query, variables):
            if "questionsAnswers" in query:
                return {"data": None, "errors": [{"message": "no permission"}]}
            return {"data": {"vendorProposals": {"edges": [{"node": node}], "pageInfo": {}}}}
        error, ask = self.sync(execute)
        self.assertIsNone(error)
        self.assertEqual(sum("questionsAnswers" in c[0][1] for c in ask.call_args_list), 1)     # asked once only
        self.assertEqual(db.list_proposals()[0]["letter"], "Mine")

    def test_a_real_failure_is_still_reported(self):
        error, _ = self.sync(lambda *a: {"errors": [{"message": "Authentication failed"}]})
        self.assertIn("Authentication failed", error)
        self.assertFalse(account._answers_refused)


class TestPage(MemoryBase):
    def test_teach_check_edit_and_remove(self):
        with mock.patch("memory.threading.Thread", lambda target, daemon: mock.Mock(start=target)), \
                self.model({"do": "add", "kind": "fact", "text": "Works in EST hours.", "from": "T1", "quote": "EST", "check": ""},
                           {"do": "add", "kind": "fact", "text": "<b>Maybe</b>", "from": "T1", "quote": "no such words", "check": ""}):
            self.web.post("/memory/teach", data={"text": "I work EST hours"})
        self.assertEqual(db.get_setting("memory_inbox"), [])
        page = self.web.get("/memory").get_data(as_text=True)
        self.assertIn("Works in EST hours.", page)
        self.assertIn("It&#39;s right, use it", page.replace("It's", "It&#39;s"))
        self.assertNotIn("<b>Maybe</b>", page)
        waiting, fact = db.notes("check")[0]["note_id"], db.notes("on")[0]["note_id"]
        self.web.post(f"/memory/{waiting}", data={"action": "use", "text": "Confirmed"})
        self.web.post(f"/memory/{fact}", data={"action": "remove"})
        self.assertEqual((self.texts(), self.texts("off")), (["Confirmed"], ["Works in EST hours."]))
        self.assertEqual(self.web.get("/memory").status_code, 200)
        self.assertEqual(self.web.post("/memory/nope", data={"action": "use"}).status_code, 302)

    def test_needs_a_sign_in(self):
        from test_flow import flask_app
        stranger = flask_app.test_client()
        self.assertEqual(stranger.get("/memory").status_code, 302)
        stranger.post("/memory/teach", data={"text": "x"})
        self.assertIsNone(db.get_setting("memory_inbox"))


class TestDraftIsKept(MemoryBase):
    def test_the_bots_version_survives_your_edit(self):
        with mock.patch("cover_letter.draft", return_value=dict(GOOD)), mock.patch("applied_jobs.similar_applied", return_value=None):
            pipeline.process_job(job("5", amount=1500), FILTERS)
        self.web.post("/jobs/5/letter", data={"letter": "Mine", "action": "save"})
        app = db.get_application("5")
        self.assertEqual((app["letter"], json.loads(app["draft"])["letter"]), ("Mine", GOOD["cover_letter"]))


if __name__ == "__main__":
    unittest.main()
