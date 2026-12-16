"""
upwork_client.py — Wraps the python-upwork-oauth2 SDK.

Handles token loading, persistence, and automatic refresh.
"""

import json
import logging
import os
import re
import threading
import time

# Allow OAuth2 over plain HTTP (needed for localhost development)
os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"

import upwork
from oauthlib.oauth2 import OAuth2Error
from upwork.routers import graphql

import config
import db

logger = logging.getLogger(__name__)


def _load_token() -> dict | None:
    """Load the saved OAuth2 token (database if it outlives deploys, else a file), or None."""
    token = None
    if db.is_persistent():
        token = db.get_setting("upwork_token")
    elif os.path.exists(config.TOKEN_FILE):
        try:
            with open(config.TOKEN_FILE, "r") as f:
                token = json.load(f)
        except json.JSONDecodeError:
            pass
    return token if token and "access_token" in token and "refresh_token" in token else None


def save_token(token: dict) -> None:
    """Persist an OAuth2 token dict."""
    global _login_problem
    _login_problem = None
    if db.is_persistent():
        db.set_setting("upwork_token", dict(token))
        return
    os.makedirs(os.path.dirname(config.TOKEN_FILE), exist_ok=True)
    with open(config.TOKEN_FILE, "w") as f:
        json.dump(token, f, indent=2)
    logger.info("Token saved to %s", config.TOKEN_FILE)


def has_valid_token() -> bool:
    """Return True if a saved token exists with the required fields."""
    return _load_token() is not None


def build_config(token: dict | None = None) -> upwork.Config:
    """
    Build an upwork.Config.

    If *token* is provided it will be embedded so the SDK sets up
    automatic refresh.  Otherwise the config is suitable for starting
    the authorization-code flow.
    """
    cfg: dict = {
        "client_id": config.UPWORK_CLIENT_ID,
        "client_secret": config.UPWORK_CLIENT_SECRET,
        "redirect_uri": config.UPWORK_REDIRECT_URI,
    }
    if token:
        cfg["token"] = token
    return upwork.Config(cfg)


def get_client(org_uid: str | None = None) -> upwork.Client:
    """
    Return an authenticated upwork.Client, ready to make API calls.

    Pass `org_uid` (e.g. the agency's) to act inside that organization: the SDK then
    sends X-Upwork-API-TenantId, which decides whose Connects are spent and which
    account's proposals are listed. Without it Upwork uses the token owner's personal
    organization.

    Loads the saved token, builds the SDK client with auto-refresh,
    and patches the token_updater so refreshed tokens are persisted.
    """
    token = _load_token()
    if token is None:
        raise RuntimeError(
            "No saved token found. Run the auth server first "
            "(python entrypoint.py) or use --cli mode."
        )

    cfg = build_config(token)
    client = upwork.Client(cfg)
    if org_uid:
        client.set_org_uid_header(org_uid)

    # Patch: also persist to disk whenever the SDK refreshes the token
    original_updater = client.refresh_config_from_access_token

    def _persisting_updater(new_token: dict) -> None:
        original_updater(new_token)
        save_token(new_token)
        logger.info("Token auto-refreshed and persisted.")

    # The underlying OAuth2Session stores the updater
    if hasattr(client, "_Client__oauth") and client._Client__oauth is not None:
        client._Client__oauth.token_updater = _persisting_updater

    return client


# Upwork's refresh token works once, so two threads must never refresh at the same time.
_refresh_lock = threading.Lock()


def _use_latest_token(client: upwork.Client) -> bool:
    """Take over a login another thread refreshed. True if it is about to expire."""
    session = getattr(client, "_Client__oauth", None)
    latest = _load_token()
    if session is None or latest is None:
        return False
    if latest["access_token"] != (session.token or {}).get("access_token"):
        session.token = latest
        client.config.token = latest
    return float(latest.get("expires_at") or 0) < time.time() + 60


# Why Upwork refuses the saved login, or None while it works.
_login_problem: str | None = None
_renewal_failed: tuple[str, float] = ("", 0.0)      # (access token, when), so we don't hammer Upwork
RENEW_AGAIN_AFTER = 600


def login_problem() -> str | None:
    return _login_problem


def login_works() -> bool:
    """There is a saved login and Upwork isn't refusing it."""
    return has_valid_token() and _login_problem is None


def _is_refused(reply) -> bool:
    """A login Upwork doesn't accept comes back as a bare {"message": "Authentication failed"}.
    (A missing permission is different: that is listed under "errors".)"""
    return (isinstance(reply, dict) and "data" not in reply and not reply.get("errors")
            and bool(re.search(r"authenticat|unauthori[sz]ed|token", str(reply.get("message") or reply.get("error") or ""), re.I)))


def _readable(reply) -> dict:
    """Put whatever Upwork said under "errors", where every caller looks. The SDK ignores the HTTP
    status, so a refused or rate-limited request would otherwise look like an empty result."""
    if isinstance(reply, dict) and ("data" in reply or reply.get("errors")):
        return reply
    said = (reply.get("message") or reply.get("error_description") or reply.get("error")) if isinstance(reply, dict) else None
    return {"data": None, "errors": [{"message": str(said or f"Unexpected answer from Upwork: {str(reply)[:150]}")}]}


def _renew_login(client: upwork.Client) -> bool:
    """Upwork refused the login before its time was up: get a new one. True if it is worth asking again."""
    global _renewal_failed
    session = getattr(client, "_Client__oauth", None)
    if session is None:
        return False
    refused = (session.token or {}).get("access_token")
    with _refresh_lock:
        latest = _load_token()
        if latest and latest["access_token"] != refused:        # another thread already did it
            _use_latest_token(client)
            return True
        if _renewal_failed[0] == refused and time.time() - _renewal_failed[1] < RENEW_AGAIN_AFTER:
            return False
        try:
            token = session.refresh_token(session.auto_refresh_url, **session.auto_refresh_kwargs)
            session.token_updater(token)
            logger.info("Upwork refused the login, so it was renewed.")
            return True
        except Exception as exc:
            logger.error("Upwork refused the login and renewing it failed: %s", exc)
            _renewal_failed = (refused, time.time())
            return False


def _send(client: upwork.Client, body: dict, save: bool):
    if save and _use_latest_token(client):
        with _refresh_lock:
            _use_latest_token(client)       # it may have been refreshed while we waited
            return graphql.Api(client).execute(body)
    return graphql.Api(client).execute(body)


def execute_graphql(client: upwork.Client, query: str, variables: dict, save: bool = True) -> dict:
    """Execute a GraphQL query and return the parsed response; anything that went wrong is under
    "errors". Pass save=False for a login that isn't the bot's (yet), so the two are never mixed up."""
    global _login_problem
    body = {"query": query, "variables": variables}
    try:
        reply = _send(client, body, save)
        # A refused request was never carried out, so asking again can't send anything twice.
        if save and _is_refused(reply) and _renew_login(client):
            reply = _send(client, body, save)
    except OAuth2Error as exc:              # the login ran out and Upwork won't renew it
        if save:
            _login_problem = str(exc)[:200] or "the login couldn't be renewed"
        raise
    if save:
        if _is_refused(reply):
            _login_problem = _readable(reply)["errors"][0]["message"][:200]
        elif isinstance(reply, dict) and reply.get("data"):
            _login_problem = None
    return _readable(reply)
