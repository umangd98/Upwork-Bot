"""Offline tests: the web portal, sign-in, rules and auto-apply limits."""
import os
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_flow import GOOD, Base, flask_app, job  # noqa: E402

import access  # noqa: E402
import account  # noqa: E402
import config  # noqa: E402
import countries  # noqa: E402
import db  # noqa: E402
import details  # noqa: E402
import filters  # noqa: E402
import pipeline  # noqa: E402
import settings  # noqa: E402

NOW = datetime.now(timezone.utc).isoformat()


def found(jid, title="n8n automation", fixed=1500, country="United States", **client):
    return {**job(jid, amount=fixed, title=title), "ciphertext": f"~02{jid}", "publishedDateTime": NOW,
            "client": {"location": {"country": country}, "verificationStatus": "VERIFIED", "totalReviews": 10,
                       "totalFeedback": 4.9, "totalSpent": {"rawValue": "20000"}, "totalHires": 30,
                       "totalPostedJobs": 50, **client}}


class PortalBase(Base):
    def setUp(self):
        super().setUp()
        conn = db._connect()
        for table in ("jobs", "proposals", "settings", "applications", "notified_jobs"):
            conn.execute(f"DELETE FROM {table}")
        conn.commit()
        conn.close()
        config.AUTO_APPLY_ENABLED = False
        self.web = flask_app.test_client()
        self.web.get(f"/open/{self.link()}")

    @staticmethod
    def link(seconds=600):
        expires = int(time.time()) + seconds
        return f"{expires}/{access._signature(expires)}"

    def store(self, *jobs):
        db.save_jobs([filters.evaluate(j, config.load_filters()) for j in jobs])


class TestAccess(PortalBase):
    PAGES = ("/", "/jobs", "/jobs/1", "/applied", "/connects", "/rules", "/metrics")

    def test_every_page_needs_a_sign_in(self):
        stranger = flask_app.test_client()
        for path in self.PAGES:
            self.assertEqual(stranger.get(path).headers.get("Location"), "/signin", path)
        for rule in flask_app.url_map.iter_rules():
            if rule.endpoint.startswith("portal.") and "POST" in rule.methods:
                path = rule.rule.replace("<job_id>", "1")
                self.assertEqual(stranger.post(path).status_code, 403, path)

    def test_signed_links(self):
        for bad in (self.link(-5), f"{int(time.time()) + 600}/{'0' * 40}"):
            visitor = flask_app.test_client()
            visitor.get(f"/open/{bad}")
            self.assertEqual(visitor.get("/").status_code, 302)
        self.assertEqual(self.web.get("/").status_code, 200)

    def test_forms_from_other_sites_are_refused(self):
        self.assertEqual(self.web.post("/check-now", headers={"Origin": "https://evil.test"}).status_code, 403)
        self.assertEqual(self.web.post("/check-now", headers={"Origin": "http://localhost"}).status_code, 302)

    def _login(self, companies, connected):
        client = mock.Mock(get_authorization_url=lambda: ("https://upwork.test/auth", "st"),
                           get_access_token=lambda url: {"access_token": "a", "refresh_token": "r"})
        reply = {"data": {"companySelector": companies}}
        visitor = flask_app.test_client()
        with mock.patch("access.upwork.Client", return_value=client), mock.patch("upwork_client.build_config"), \
                mock.patch("upwork_client.execute_graphql", return_value=reply), \
                mock.patch("upwork_client.has_valid_token", return_value=connected), \
                mock.patch.object(config, "UPWORK_AGENCY_ORG_ID", "77"), \
                mock.patch("upwork_client.save_token") as save, mock.patch("scheduler.start_scheduler") as start:
            visitor.get("/login")
            stolen = flask_app.test_client().get("/callback?state=other&code=1")
            self.assertIn("login_again", stolen.headers["Location"])
            visitor.get("/callback?state=st&code=1")
        return visitor.get("/").status_code == 200, save.called, start.called

    def test_upwork_sign_in(self):
        ours, other = {"items": [{"organizationId": "77"}]}, {"items": [{"organizationId": "5"}]}
        self.assertEqual(self._login(ours, False), (True, True, True))
        self.assertEqual(self._login(other, False), (False, False, False))     # a stranger's account
        self.assertEqual(self._login(None, False), (False, True, True))        # can't tell: connect, don't let in
        self.assertEqual(self._login(None, True), (False, False, False))       # can't tell: keep our login

    def test_the_watchdog_still_notices_a_logged_out_bot(self):
        secret = {"Authorization": f"Bearer {config.BOT_API_SECRET}"}
        self.assertEqual(self.web.get("/api/status", headers=secret).status_code, 200)
        with mock.patch("upwork_client.has_valid_token", return_value=False):
            self.assertEqual(self.web.get("/api/status", headers=secret).status_code, 404)
            self.assertEqual(self.web.get("/api/status").status_code, 403)

    def test_callback_must_come_from_the_same_browser(self):
        access._logins["abc"] = (time.time(), mock.Mock())
        reply = flask_app.test_client().get("/callback?state=abc&code=1")
        self.assertIn("login_again", reply.headers["Location"])


class TestPages(PortalBase):
    def test_lists_split_matches_from_filtered_jobs(self):
        self.store(found("1", "n8n automation"), found("2", "n8n help", fixed=100),
                   found("3", "n8n build", country="Pakistan"))
        self.assertEqual(db.job_counts(), {"review": 0, "matches": 1, "filtered": 2, "skipped": 0, "sent": 0, "all": 3})
        page = self.web.get("/jobs?view=filtered").get_data(as_text=True)
        self.assertIn("Budget $100 is under", page)
        self.assertIn("Client is in Pakistan", page)
        self.assertEqual(db.list_jobs("filtered", blocker="country")[1], 1)
        self.assertEqual(db.list_jobs("all", search="N8N BUILD")[1], 1)
        self.assertEqual(self.web.get("/jobs?view=nope").status_code, 404)

    def test_every_page_opens_with_and_without_data(self):
        for path in ("/", "/jobs?view=all", "/applied", "/connects", "/rules", "/metrics"):
            self.assertEqual(self.web.get(path).status_code, 200, path)
        self.store(found("1", "<script>alert(1)</script> n8n"))
        db.save_proposals([{"proposal_id": "p", "job_id": "1", "title": "T", "status": "Accepted", "sent_at": NOW}])
        db.set_setting("connects", {"balance": 623, "free": None, "paid": None, "error": None, "checked_at": NOW,
                                    "history": [{"amount": 26, "type": "DEBIT", "at": NOW, "title": "T", "reason": None}]})
        for path in ("/", "/jobs?view=all", "/jobs/1", "/applied", "/connects"):
            reply = self.web.get(path)
            self.assertEqual(reply.status_code, 200, path)
            self.assertNotIn("<script>alert(1)", reply.get_data(as_text=True))

    def test_write_edit_and_send_a_filtered_job(self):
        self.store(found("2", "n8n help", fixed=100))
        with mock.patch("portal.threading.Thread", lambda target, args, daemon: mock.Mock(start=lambda: target(*args))), \
                mock.patch("cover_letter.draft", return_value=dict(GOOD)), mock.patch("applied_jobs.similar_applied", return_value=None):
            self.web.post("/jobs/2/draft")
        self.assertEqual(db.get_application("2")["status"], "pending")
        self.assertEqual(db.job_counts()["review"], 1)
        self.web.post("/jobs/2/letter", data={"letter": "Better letter", "bid": "450", "action": "save"})
        app = db.get_application("2")
        self.assertEqual((app["letter"], app["bid"], app["status"]), ("Better letter", 450, "pending"))
        with mock.patch("pipeline.apply_application", return_value={"ok": True, "message": "Sent"}) as send:
            self.web.post("/jobs/2/letter", data={"letter": "Better letter", "bid": "nonsense", "action": "apply"})
            send.assert_not_called()
            self.web.post("/jobs/2/letter", data={"letter": "Better letter", "bid": "450", "action": "apply"})
            self.assertEqual(send.call_args[0][0], "2")

    def test_skip_and_bring_back(self):
        self.store(found("1"))
        self.web.post("/jobs/1/skip")
        self.assertEqual(db.job_counts()["skipped"], 1)
        self.web.post("/jobs/1/restore")
        self.assertEqual(db.job_counts()["matches"], 1)

    def test_add_a_job_by_link(self):
        posting = {"id": "2130000000000000001", "content": {"title": "Pasted job", "description": "n8n"},
                   "contractTerms": {"fixedPriceContractTerms": {"amount": {"rawValue": "900"}}}}
        with mock.patch("details.fetch", return_value=posting):
            reply = self.web.post("/jobs/add", data={"link": "https://www.upwork.com/jobs/Some-title_~022130000000000000001/?source=x"})
        self.assertTrue(reply.headers["Location"].endswith("/jobs/2130000000000000001"))
        self.assertEqual(db.filter_unseen(["2130000000000000001"]), set())      # the bot won't draft it on its own
        self.assertIsNone(details.job_id_from("https://evil.test/nothing"))


class TestRules(PortalBase):
    def form(self, **changes):
        current, out = config.load_filters(), {}
        for f in settings.filter_fields():
            value = f.shown(current)
            if f.kind != "switch" or value:
                out[f.name] = "on" if f.kind == "switch" else str(value if value is not None else "")
        return {**out, **changes}

    def test_saving_the_page_unchanged_changes_nothing(self):
        before = config.load_filters()
        self.web.post("/rules", data=self.form(action="save"))
        self.assertEqual(config.load_filters(), before)

    def test_changed_rules_apply_to_stored_jobs_and_can_be_reset(self):
        self.store(found("2", "n8n help", fixed=100))
        preview = self.web.post("/rules/try", data=self.form(budget_min="50")).get_json()
        self.assertEqual((preview["total"], config.load_filters()["budget_min"]), (1, config.load_filters({})["budget_min"]))
        self.web.post("/rules", data=self.form(**{"budget_min": "50", "scoring-min_score": "0", "action": "save"}))
        self.assertEqual(config.load_filters()["budget_min"], 50)
        self.assertEqual(db.job_counts()["matches"], 1)
        self.web.post("/rules", data={"action": "reset"})
        self.assertEqual(config.load_filters(), config.load_filters({}))
        self.assertEqual(db.job_counts()["filtered"], 1)

    def test_bad_values_are_refused(self):
        self.web.post("/rules", data=self.form(budget_min="lots", action="save"))
        self.assertEqual(settings.saved(), {})
        self.assertIn("problems", self.web.post("/rules/try", data=self.form(min_rating="9")).get_json())

    def test_auto_apply_needs_a_permanent_database(self):
        data = {f.name: str(f.shown(config.load_filters()) or 0) for f in settings.AUTO} | {"enabled": "on"}
        for permanent in (False, True):
            with mock.patch("portal.db", mock.Mock(wraps=db, is_persistent=lambda: permanent)):
                self.web.post("/rules/auto", data=data)
            self.assertEqual(pipeline.auto_apply_on(config.load_filters()), permanent)

    def test_auto_apply_limits(self):
        limits = {"min_score": 70, "max_applicants": 30, "min_client_spend": 5000, "keep_connects": 100}
        rules = {"apply": {"auto": limits}}
        good = {**found("1"), "fit_score": 80, "totalApplicants": 10}
        self.assertEqual(len(pipeline.auto_apply_blockers(good, rules)), 1)     # Connects balance unknown
        db.set_setting("connects", {"balance": 500})
        self.assertEqual(pipeline.auto_apply_blockers(good, rules), [])
        bad = {**found("2", totalSpent={"rawValue": "10"}), "fit_score": 50, "totalApplicants": 55}
        db.set_setting("connects", {"balance": 20})
        self.assertEqual(len(pipeline.auto_apply_blockers(bad, rules)), 4)


class TestRulesEngine(unittest.TestCase):
    def codes(self, item, **changes):
        return {b["code"] for b in filters.evaluate(item, {**config.load_filters({}), **changes})["blockers"]} - {"score"}

    def test_countries_match_however_upwork_writes_them(self):
        for text in ("USA", "us", "United States", "united states of america"):
            self.assertEqual(countries.normalize(text), "United States")
        self.assertEqual(self.codes(found("1", country="GBR"), locations=["United Kingdom"]), set())
        self.assertEqual(self.codes(found("1", country="Pakistan"), locations=["United Kingdom"]), {"country"})

    def test_rates_the_client_never_set(self):
        item = {**found("1"), "amount": {"rawValue": "0"}, "hourlyBudgetType": "DEFAULT",
                "hourlyBudgetMin": {"rawValue": "15"}, "hourlyBudgetMax": {"rawValue": "35"}}
        self.assertEqual(self.codes(item, allow_unstated_rate=True, hourly_rate_min=40), set())
        self.assertEqual(self.codes(item, allow_unstated_rate=False, hourly_rate_min=40), {"no_rate"})
        self.assertEqual(self.codes({**item, "hourlyBudgetType": "MANUAL"}, allow_unstated_rate=True, hourly_rate_min=40), {"rate"})

    def test_unrated_clients_are_not_badly_rated(self):
        item = found("1", totalReviews=0, totalFeedback=0)
        self.assertEqual(self.codes(item, min_reviews=0, min_rating=4.2), set())
        self.assertEqual(self.codes(found("1", totalFeedback=3.0), min_reviews=0, min_rating=4.2), {"rating"})


class TestAccount(PortalBase):
    def test_proposals_and_connects_are_copied(self):
        node = {"id": "9", "viewedByClient": True, "proposalCoverLetter": "Hi", "marketplaceJobPosting": {"id": "1", "content": {"title": "T"}},
                "terms": {"chargeRate": {"rawValue": "40"}, "connectsBid": 12},
                "auditDetails": {"createdDateTime": {"rawValue": str(int(time.time() * 1000) - 3600_000)}}}

        def reply(client, query, variables):
            if "vendorProposals" in query:
                edges = [{"node": node}] if variables["filter"]["status_eq"] == "Accepted" else []
                return {"data": {"vendorProposals": {"edges": edges, "pageInfo": {"hasNextPage": False}}}}
            if "connectsSummary" in query:
                return {"data": {"connectsSummary": {"connectsBalance": 623}}}
            return {"data": None, "errors": [{"message": "no permission"}]}
        with mock.patch("account.get_client"), mock.patch("account.execute_graphql", side_effect=reply):
            self.assertIsNone(account.sync_proposals())
            self.assertIsNone(account.sync_connects())
        self.assertEqual(db.list_proposals()[0]["title"], "T")
        self.assertEqual(db.proposals_since(24), 1)
        saved = db.get_setting("connects")
        self.assertEqual((saved["balance"], saved["history_error"]), (623, "no permission"))

    def test_a_refusal_keeps_the_last_balance_and_says_why(self):
        db.set_setting("connects", {"balance": 600})
        with mock.patch("account.get_client", side_effect=RuntimeError("not allowed")):
            self.assertEqual(account.sync_connects(), "not allowed")
        self.assertEqual(db.get_setting("connects")["balance"], 600)
        self.assertIn("not allowed", self.web.get("/connects").get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
