"""Offline tests: seeing the top boosts, boosting when sending, and what boosts did."""
import os
import sqlite3
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_flow import FILTERS, flask_app, job  # noqa: E402
from test_portal import PortalBase, found  # noqa: E402

import account  # noqa: E402
import applier  # noqa: E402
import boosts  # noqa: E402
import config  # noqa: E402
import db  # noqa: E402
import pipeline  # noqa: E402

JOB = "2133045465816666291"


def bids(*amounts):
    return {"data": {"bidsForJob": {"bids": [{"amount": a} for a in amounts]}}}


def row(amount, reason, kind="DEBIT", jid=JOB):
    return {"amount": amount, "type": kind, "reason": reason, "job_id": f"~02{jid}", "title": "T", "at": None}


class TestPlaces(unittest.TestCase):
    def test_place(self):
        top = [60, 45, 30, 20]
        self.assertEqual([boosts.place(n, top) for n in (61, 60, 46, 21, 20, 5)], [1, 2, 2, 4, 5, 5])
        self.assertEqual(boosts.place(1, []), 1)
        self.assertEqual(boosts.place(1, [60, 45]), 3)       # free slots


class TestBoosts(PortalBase):
    def setUp(self):
        super().setUp()
        self.store(found(JOB))
        db.add_application(JOB, "approval", "T", job(JOB, amount=1500), "Hello", 1500)
        db.set_setting("connects", {"balance": 600})
        patch = mock.patch("boosts.get_client")
        patch.start()
        self.addCleanup(patch.stop)

    def upwork(self, reply):
        kind = {"side_effect": reply} if isinstance(reply, Exception) else {"return_value": reply}
        return mock.patch("boosts.execute_graphql", **kind)

    def send(self, boost, action="apply"):
        page = self.web.post(f"/jobs/{JOB}/letter", follow_redirects=True,
                             data={"letter": "Hello", "bid": "1500", "boost": boost, "action": action})
        return page.get_data(as_text=True)

    def test_top_bids_are_shown_and_kept(self):
        with self.upwork(bids(30, 60, 20, 45, 10)):
            seen = self.web.post(f"/jobs/{JOB}/boosts").get_json()
        self.assertEqual((seen["bids"], seen["error"], seen["ago"]), ([60, 45, 30, 20], None, "just now"))
        self.assertIn("[60, 45, 30, 20]", self.web.get(f"/jobs/{JOB}").get_data(as_text=True))
        with self.upwork({"data": None, "errors": [{"message": "not allowed"}]}):
            seen = self.web.post(f"/jobs/{JOB}/boosts").get_json()
        self.assertEqual((seen["bids"], seen["error"]), ([60, 45, 30, 20], "not allowed"))

    def test_nobody_boosted_yet(self):
        with self.upwork(bids()):
            self.assertEqual(self.web.post(f"/jobs/{JOB}/boosts").get_json()["bids"], [])

    def test_a_losing_or_unknown_boost_sends_nothing(self):
        with self.upwork(bids(60, 45, 30, 20)):
            self.assertIn("It takes 21 or more", self.send("20"))
        with self.upwork(RuntimeError("down")):
            self.assertIn("Nothing was sent", self.send("50"))
        self.assertEqual(self.applied, [])
        self.assertEqual(db.get_application(JOB)["status"], "pending")

    def test_limits(self):
        for text, reason in (("151", "over your limit of 150"), ("2.5", "whole number"), ("-5", "whole number"), ("abc", "whole number")):
            self.assertIn(reason, self.send(text), text)
        db.set_setting("connects", {"balance": 40})
        self.assertIn("You have 40 Connects", self.send("40"))
        self.assertEqual(self.applied, [])

    def test_a_winning_boost_goes_out_and_the_charge_is_checked(self):
        def synced(taken):
            def run():
                db.set_setting("connects", {"history": [row(-15, "JOB_BID"), row(-taken, "SPONSORED_PROPOSAL_AUCTION_DEPOSIT")]})
            return run
        for taken, text in ((46, "Boosted with 46 Connects"), (31, "Upwork took 31 Connects for the boost, not the 46")):
            db.update_application(JOB, status="pending")
            with self.upwork(bids(60, 45)), mock.patch("account.sync_connects", side_effect=synced(taken)):
                self.assertIn(text, self.send("46"))
        with mock.patch("account.sync_connects", return_value="refused"):
            self.assertIn("Check on Upwork", boosts.check_charge(JOB, 46))

    def test_without_a_boost_nothing_changes(self):
        with self.upwork(RuntimeError("must not be asked")) as asked:
            self.assertIn("Applied (proposal", self.send("0"))
        asked.assert_not_called()
        self.assertIsNone(db.get_application(JOB)["boost"])

    def test_saved_boost_shows_on_the_slack_link_and_survives_it(self):
        import events
        self.send("46", action="save")
        page = flask_app.test_client().get(f"/review/{JOB}/{events.review_token(JOB)}").get_data(as_text=True)
        self.assertIn("boost of 46 Connects", page)

    def test_payloads(self):
        app = {"job_id": JOB, "letter": "Hi", "bid": 1500, "boost": 46}
        self.assertEqual(applier.build_input(app, job(JOB, amount=1500), FILTERS)["boostBidAmount"], 46)
        self.assertEqual(applier.build_mcp_params(app, job(JOB, amount=1500), FILTERS)["boost_connects"], 46)
        self.assertNotIn("boost_connects", applier.build_mcp_params({**app, "boost": None}, job(JOB, amount=1500), FILTERS))

    def test_auto_apply_never_boosts(self):
        config.AUTO_APPLY_ENABLED = True
        item = found("77", fixed=1500)
        with mock.patch("applied_jobs.is_applied", return_value=False), mock.patch("screening.fetch", return_value=[]), \
                mock.patch("applied_jobs.similar_applied", return_value=None):
            pipeline.process_job(item, {**FILTERS, "apply": {**FILTERS.get("apply", {}), "auto": {}}})
        self.assertEqual(db.get_application("77")["status"], "applied")
        self.assertIsNone(db.get_application("77")["boost"])


class TestResults(PortalBase):
    def test_refunds_and_final_charges(self):
        deposit, refund = "Sponsored proposal auction deposit", "SPONSORED_PROPOSAL_AUCTION_REFUND"
        history = [row(-15, "Job application"), row(-83, deposit), row(83, refund, "REFUND_CREDIT"), row(-83, deposit),
                   row(-21, deposit, jid="2130896981178561948"), row(21, refund, "CREDIT", "2130896981178561948"),
                   row(137, refund, "CREDIT", "2130350607030441618")]
        self.assertEqual(boosts.by_job(history), {JOB: {"bid": 83, "paid": 83}, "2130896981178561948": {"bid": 21, "paid": 0}})
        mine = [{"boost": 98, "viewed": 1, "status": "Activated"}, {"boost": None, "viewed": 0, "status": "Accepted"}]
        got = boosts.results(mine, history)
        self.assertEqual((got["count"], got["returned"], got["paid"]), (2, 1, 83))
        self.assertEqual((got["boosted"]["opened_pct"], got["normal"]["opened_pct"]), (100, 0))

    def test_applied_page_compares(self):
        db.save_proposals([{"proposal_id": "1", "job_id": JOB, "title": "T", "status": "Accepted", "boost": 98, "viewed": False},
                           {"proposal_id": "2", "job_id": "5", "title": "U", "status": "Accepted", "viewed": True}])
        db.set_setting("connects", {"history": [row(-83, "Sponsored proposal auction deposit")]})
        page = self.web.get("/applied").get_data(as_text=True)
        self.assertIn("Does boosting help?", page)
        self.assertIn("Boosted with 83", page)               # Upwork's 98 includes the cost of applying

    def test_history_is_read_to_the_end(self):
        def reply(client, query, variables):
            if "connectsSummary" in query:
                return {"data": {"connectsSummary": {"connectsBalance": 5}}}
            page = int(variables["pagination"].get("after", 0))
            rows = [{"amount": {"rawValue": "-1"}, "transactionType": "DEBIT"}] if page < 3 else []
            return {"data": {"connectUsageHistory": {"transactions": rows, "pageInfo": {"endCursor": str(page + 1)}}}}
        with mock.patch("account.get_client"), mock.patch("account.execute_graphql", side_effect=reply):
            self.assertIsNone(account.sync_connects())
        self.assertEqual(len(db.get_setting("connects")["history"]), 3)

    def test_an_older_database_gets_the_new_columns(self):
        os.remove(config.DB_FILE)
        conn = sqlite3.connect(config.DB_FILE)
        conn.execute("CREATE TABLE applications (job_id TEXT PRIMARY KEY, status TEXT NOT NULL, mode TEXT NOT NULL, title TEXT, job_json TEXT, "
                     "letter TEXT, bid DOUBLE PRECISION, slack_ts TEXT, slack_channel TEXT, proposal_id TEXT, error TEXT, created_at TEXT NOT NULL, applied_at TEXT)")
        conn.commit()
        conn.close()
        db.add_application("1", "approval", "T", {}, "x", 1)
        db.update_application("1", boost=5)
        self.assertEqual(db.get_application("1")["boost"], 5)


if __name__ == "__main__":
    unittest.main()
