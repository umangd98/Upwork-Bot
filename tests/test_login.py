"""Offline tests: what happens when Upwork refuses a request or the login."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_flow import flask_app  # noqa: E402
from test_portal import PortalBase  # noqa: E402

from oauthlib.oauth2 import InvalidGrantError  # noqa: E402

import account  # noqa: E402
import config  # noqa: E402
import filters  # noqa: E402
import upwork_client  # noqa: E402

REFUSED = {"message": "Authentication failed"}      # Upwork's real answer to a bad login (HTTP 401)
OK = {"data": {"x": 1}}


class Session:
    auto_refresh_url, auto_refresh_kwargs = "https://upwork.test/token", {}

    def __init__(self, renews=True):
        self.token, self.renews, self.renewed = {"access_token": "old", "refresh_token": "r"}, renews, 0

    def refresh_token(self, url, **kwargs):
        self.renewed += 1
        if not self.renews:
            raise InvalidGrantError()
        self.token = {"access_token": "new", "refresh_token": "r2"}
        return self.token

    def token_updater(self, token):
        upwork_client.save_token(token)


class TestLogin(PortalBase):
    def setUp(self):
        super().setUp()
        upwork_client._login_problem, upwork_client._renewal_failed = None, ("", 0.0)
        self.saved = {"access_token": "old", "refresh_token": "r", "expires_at": 9e12}
        for name, new in (("_load_token", lambda: self.saved), ("save_token", self._save)):
            patch = mock.patch.object(upwork_client, name, new)
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(setattr, upwork_client, "_login_problem", None)

    def _save(self, token):
        self.saved = {**token, "expires_at": 9e12}

    def ask(self, *replies, session=None, save=True):
        client = mock.Mock(_Client__oauth=session or Session())
        with mock.patch("upwork_client.graphql.Api") as api:
            api.return_value.execute.side_effect = list(replies)
            return upwork_client.execute_graphql(client, "q", {}, save=save), api.return_value.execute.call_count

    def test_a_refused_login_is_renewed_and_the_request_repeated(self):
        self.assertEqual(self.ask(REFUSED, OK), (OK, 2))
        self.assertEqual(self.saved["access_token"], "new")
        self.assertTrue(upwork_client.login_works())

    def test_a_login_that_cannot_be_renewed_is_reported(self):
        session = Session(renews=False)
        reply, calls = self.ask(REFUSED, session=session)
        self.assertEqual((reply["errors"][0]["message"], calls), ("Authentication failed", 1))
        self.ask(REFUSED, session=session)
        self.assertEqual(session.renewed, 1)                        # doesn't hammer Upwork
        self.assertFalse(upwork_client.login_works())
        self.assertIn("Sign in with Upwork again", self.web.get("/applied").get_data(as_text=True))
        self.assertIn("connected to Upwork", flask_app.test_client().get("/signin").get_data(as_text=True))
        secret = {"Authorization": f"Bearer {config.BOT_API_SECRET}"}
        self.assertEqual(self.web.get("/api/status", headers=secret).status_code, 404)      # wakes the watchdog
        self.ask(OK)
        self.assertEqual(self.web.get("/api/status", headers=secret).status_code, 200)

    def test_an_expired_login_upwork_will_not_renew(self):
        with self.assertRaises(InvalidGrantError):
            self.ask(InvalidGrantError())
        self.assertFalse(upwork_client.login_works())

    def test_other_answers(self):
        for reply, said in (({"message": "Too Many Requests"}, "Too Many Requests"), (None, "Unexpected"), ([], "Unexpected"), ({}, "Unexpected")):
            got, calls = self.ask(reply)
            self.assertIn(said, got["errors"][0]["message"])
            self.assertEqual(calls, 1)
        denied = {"errors": [{"message": "The client or authentication token doesn't have enough permissions"}]}
        self.assertEqual(self.ask(denied), (denied, 1))             # a missing permission isn't a bad login
        self.assertTrue(upwork_client.login_works())

    def test_somebody_elses_login_never_touches_ours(self):
        self.ask(REFUSED, save=False)
        self.assertTrue(upwork_client.login_works())
        self.assertEqual(self.saved["access_token"], "old")

    def test_the_search_no_longer_fails_silently(self):
        with mock.patch("filters.get_client"), mock.patch("filters.execute_graphql", return_value=upwork_client._readable(REFUSED)):
            with self.assertRaisesRegex(filters.SearchError, "Authentication failed"):
                filters.search_all()

    def test_the_applied_page_says_why_once(self):
        with mock.patch("account.get_client"), mock.patch("account.execute_graphql", return_value=upwork_client._readable({"message": "Too Many Requests"})):
            page = self.web.post("/sync", follow_redirects=True).get_data(as_text=True)
        self.assertEqual(page.count("Too Many Requests"), 1)


if __name__ == "__main__":
    unittest.main()
