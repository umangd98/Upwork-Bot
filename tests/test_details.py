"""Offline tests: job details when the app key may not read every field."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_portal import PortalBase, found  # noqa: E402

import db  # noqa: E402
import details  # noqa: E402

JOB = "2133045465816666291"
DENIED = "The client or authentication token doesn't have enough oauth2 permissions/scopes to access: [%s]."
FIELDS = {"skills { preferredLabel }": ("classification", {"skills": [{"preferredLabel": "n8n"}]}),
          "activityStat": ("activityStat", {"applicationsBidStats": {"avgRateBid": {"rawValue": "41"}}, "jobActivity": {"totalHired": 0}}),
          "screeningQuestions": ("contractorSelection", {"proposalRequirement": {"screeningQuestions": [{"question": "Why you?"}]}}),
          "clientCompanyPublic": ("clientCompanyPublic", {"country": {"name": "Canada"}})}


class TestDetails(PortalBase):
    def setUp(self):
        super().setUp()
        details._refused.clear()
        self.addCleanup(details._refused.clear)
        self.asked = 0

    def upwork(self, *denied):
        def reply(client, query, variables):
            self.asked += 1
            for marker in denied:
                if marker in query:
                    return {"data": None, "errors": [{"message": DENIED % marker}]}
            posting = {"id": JOB}
            if "content {" in query:
                posting.update(content={"title": "Build an AI agent", "description": "d"}, workFlowState={"status": "ACTIVE"},
                               contractTerms={"fixedPriceContractTerms": {"amount": {"rawValue": "1500"}}})
            posting.update(dict(v for k, v in FIELDS.items() if k in query))
            return {"data": {"marketplaceJobPosting": posting}}
        patch, client = mock.patch("details.execute_graphql", side_effect=reply), mock.patch("details.get_client")
        patch.start(), client.start()
        self.addCleanup(patch.stop), self.addCleanup(client.stop)

    def test_never_asks_for_the_category(self):
        self.upwork("JobCategory", "category", "subCategory")
        self.assertEqual((details.fetch(JOB)["no_access"], self.asked), ([], 1))

    def test_a_pasted_job_loads_without_the_fields_we_may_not_read(self):
        self.upwork("skills { preferredLabel }", "activityStat")
        page = self.web.post("/jobs/add", data={"link": f"https://www.upwork.com/jobs/~02{JOB}"}, follow_redirects=True).get_data(as_text=True)
        self.assertIn("Build an AI agent", page)
        self.assertIn("Why you?", page)
        self.assertIn("Only on Upwork", page)
        self.asked = 0
        details.fetch(JOB)
        self.assertEqual(self.asked, 1)                     # remembers what it can't have

    def test_everything_allowed(self):
        self.upwork()
        self.store(found(JOB))
        self.assertIsNone(details.refresh(JOB))
        self.assertIn("$41", self.web.get(f"/jobs/{JOB}").get_data(as_text=True))

    def test_the_skipped_list_says_why(self):
        self.store(found("1", title="One job"), found("2", title="Two job"))
        db.add_application("1", "auto", "One", {}, "x", 1, status="skipped")
        db.update_application("1", error="scope needs ~6 weeks but $1,500 buys 1")
        db.hide_job("2", True)
        page = self.web.get("/jobs?view=skipped").get_data(as_text=True)
        self.assertIn("scope needs ~6 weeks", page)
        self.assertEqual((page.count("Skipped by the bot"), page.count("Skipped by you")), (1, 1))

    def test_other_errors_are_passed_on(self):
        with mock.patch("details.get_client"), mock.patch("details.execute_graphql", return_value={"errors": [{"message": "Not found"}]}):
            with self.assertRaisesRegex(RuntimeError, "Not found"):
                details.fetch(JOB)
            self.assertEqual(details._refused, {})


if __name__ == "__main__":
    unittest.main()
