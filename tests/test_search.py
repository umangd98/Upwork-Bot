"""Offline tests: what the job search asks for, and which emailed jobs now pass the score."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_flow  # noqa: E402,F401  (temp DB, fake SDK)

import config  # noqa: E402
import filters  # noqa: E402
import scoring  # noqa: E402

CLIENT = {"totalSpent": {"rawValue": "20000"}, "totalReviews": 10, "totalFeedback": 4.9,
          "totalHires": 30, "totalPostedJobs": 50}


def node(title, description="", fixed=None, hourly=None, **extra):
    return {"id": title, "title": title, "description": description, "client": CLIENT, "totalApplicants": 50,
            "amount": {"rawValue": fixed or 0}, "ciphertext": "~1",
            "hourlyBudgetMin": {"rawValue": hourly[0]} if hourly else None,
            "hourlyBudgetMax": {"rawValue": hourly[1]} if hourly else None, **extra}


def page(*nodes, more=None):
    return {"data": {"marketplaceJobPostingsSearch": {
        "edges": [{"node": n} for n in nodes], "pageInfo": {"hasNextPage": bool(more), "endCursor": more}}}}


class TestSearch(unittest.TestCase):
    def search(self, *replies):
        with mock.patch("filters.get_client"), \
                mock.patch("filters.execute_graphql", side_effect=list(replies)) as call:
            return filters.search_jobs(), [c.args[1] for c in call.call_args_list]

    def test_checks_every_ten_minutes_whatever_the_environment_says(self):
        with mock.patch.dict(os.environ, {"POLL_INTERVAL_MINUTES": "30"}):
            self.assertEqual(config._poll_minutes(), 10)

    def test_newest_first_on_every_page(self):
        jobs, queries = self.search(page(node("AI app", fixed=1000), more="50"), page(node("GHL help", fixed=900)))
        self.assertEqual(len(jobs), 2)
        self.assertTrue(all("sortAttributes: [{ field: RECENCY }]" in q for q in queries))
        self.assertIn('\\"Go High Level\\"', queries[0])

    def test_falls_back_to_the_old_search_if_sorting_is_refused(self):
        for refusal in ({"errors": [{"message": "bad"}], "data": {"marketplaceJobPostingsSearch": None}},
                        RuntimeError("400")):
            jobs, queries = self.search(refusal, page(node("AI app", fixed=1000), more="50"), page())
            self.assertEqual(len(jobs), 1)
            self.assertEqual(["sortAttributes" in q for q in queries], [True, False, False])

    def test_missed_jobs_now_score_high_enough(self):
        cfg = config.load_filters()["scoring"]
        for job in (node("Next.js + Supabase developer to deploy and launch an existing pharmacy directory site", fixed=1000),
                    node("Senior Full-Stack AI Engineer to Build an AI eCom Video Generation SaaS", hourly=(20, 50)),
                    node("Seeking Workaround For GHL & Meta Ads", hourly=(20, 52))):
            self.assertGreaterEqual(scoring.score_job(job, cfg)[0], cfg["min_score"], job["title"])

    def test_unwanted_jobs_still_fail(self):
        for job in (node("Build a marketing website", fixed=2000),
                    node("Email Marketing Specialist", hourly=(15, 38)),
                    node("Active Directory cleanup", fixed=2000),
                    node("Power BI dashboard", fixed=2000),
                    node("AI developer", hourly=(10, 30))):
            self.assertTrue(filters.evaluate(job, config.load_filters({}))["blockers"], job["title"])


class TestStoredJobs(unittest.TestCase):
    def test_turned_down_jobs_are_kept_with_the_reason(self):
        with mock.patch("filters.get_client"), \
                mock.patch("filters.execute_graphql", return_value=page(node("AI app", fixed=1000), node("AI bot", fixed=90))):
            jobs = filters.search_all()
        self.assertEqual([[b["code"] for b in j["blockers"]] for j in jobs][0], [])
        self.assertIn("budget", [b["code"] for b in jobs[1]["blockers"]])

    def test_only_the_fallback_search_lets_upwork_narrow_it_down(self):
        rules = config.load_filters({})
        self.assertNotIn("United States", filters._build_search_query(rules, "0", True))
        self.assertIn("United States", filters._build_search_query(rules, "0", False))

    def test_stops_at_a_page_it_already_knows(self):
        replies = [page(node("AI app", fixed=1000), more="50")]
        with mock.patch("filters.get_client"), mock.patch("filters.execute_graphql", side_effect=replies) as call, \
                mock.patch("db.known_jobs", return_value={"AI app"}):
            filters.search_all()
        self.assertEqual(call.call_count, 1)


if __name__ == "__main__":
    unittest.main()
