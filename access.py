"""
access.py — Who may open the portal, and the Upwork login.

Three ways in, all ending in the same signed cookie:
  * Sign in with Upwork: the account must belong to our agency. This is also how the bot
    itself is connected, so after a deploy one login does both.
  * The link in the bot's "started" and "running" Slack messages. It expires.
  * DASHBOARD_PASSWORD, if it is set.
"""

import hashlib
import hmac
import logging
import os
import secrets
import time
from functools import wraps
from urllib.parse import urlsplit

os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"   # plain http on localhost

import upwork
from flask import Blueprint, abort, redirect, render_template, request, session, url_for

import config
import upwork_client

logger = logging.getLogger(__name__)

access = Blueprint("access", __name__)

SESSION_DAYS = 30
LINK_DAYS = 7
LOGIN_MINUTES = 15
_logins: dict[str, tuple[float, upwork.Client]] = {}    # OAuth state -> (started, client)


def secret_key() -> str:
    """Signs the cookies. Derived, so it survives restarts without another setting."""
    base = config.BOT_API_SECRET or config.UPWORK_CLIENT_SECRET
    return hashlib.sha256(f"portal:{base}".encode()).hexdigest() if base else secrets.token_hex(32)


def _signature(expires: int) -> str:
    return hmac.new(config.BOT_API_SECRET.encode(), f"portal:{expires}".encode(), hashlib.sha256).hexdigest()[:40]


def portal_link() -> str | None:
    """Sign-in link for Slack, or None without a secret or HTTPS address."""
    if not (config.BOT_API_SECRET and config.PUBLIC_URL):
        return None
    expires = int(time.time()) + LINK_DAYS * 86400
    return f"{config.PUBLIC_URL}/open/{expires}/{_signature(expires)}"


def sign_in() -> None:
    session.clear()
    session.permanent = True
    session["in"] = True


def required(view):
    """Only for signed-in people; forms must come from our own pages."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not session.get("in"):
            if request.method != "GET":
                abort(403)
            return redirect(url_for("access.signin"))
        origin = request.headers.get("Origin")
        if request.method == "POST" and origin and urlsplit(origin).netloc != request.host:
            abort(403)
        return view(*args, **kwargs)
    return wrapper


@access.get("/signin")
def signin():
    return render_template("signin.html", password=bool(config.DASHBOARD_PASSWORD),
                           connected=upwork_client.has_valid_token(), error=request.args.get("error"))


@access.post("/signin")
def signin_password():
    given = request.form.get("password", "")
    if not config.DASHBOARD_PASSWORD or not hmac.compare_digest(given.encode(), config.DASHBOARD_PASSWORD.encode()):
        time.sleep(1)       # slows down guessing
        return redirect(url_for("access.signin", error="wrong_password"))
    sign_in()
    return redirect("/")


@access.get("/open/<int:expires>/<signature>")
def open_link(expires, signature):
    if not config.BOT_API_SECRET or not hmac.compare_digest(signature.encode(), _signature(expires).encode()):
        abort(404)
    if expires < time.time():
        return redirect(url_for("access.signin", error="expired"))
    sign_in()
    return redirect("/")


@access.post("/signout")
def signout():
    session.clear()
    return redirect(url_for("access.signin"))


# ---------------------------------------------------------------------------
# Sign in with Upwork
# ---------------------------------------------------------------------------

def is_our_account(client) -> bool | None:
    """Does this Upwork login belong to our agency? None if Upwork wouldn't say."""
    if not config.UPWORK_AGENCY_ORG_ID:
        return None
    try:
        result = upwork_client.execute_graphql(
            client, "query { companySelector { items { organizationId } } }", {}, save=False)
        items = ((result or {}).get("data") or {}).get("companySelector", {}).get("items")
    except Exception as exc:
        logger.warning("Could not check whose Upwork account this is: %s", exc)
        return None
    if items is None:
        logger.warning("Upwork didn't list this account's companies: %s", (result or {}).get("errors"))
        return None
    return config.UPWORK_AGENCY_ORG_ID in {str(i.get("organizationId")) for i in items}


@access.get("/login")
def login():
    now = time.time()
    for state, (started, _) in list(_logins.items()):
        if now - started > LOGIN_MINUTES * 60:
            _logins.pop(state, None)
    client = upwork.Client(upwork_client.build_config())
    url, state = client.get_authorization_url()
    _logins[state] = (now, client)
    session["login_state"] = state      # the same browser has to come back with it
    return redirect(url)


@access.get("/callback")
def callback():
    state = request.args.get("state", "")
    started, client = _logins.pop(state, (0, None))
    if client is None or state != session.get("login_state") or time.time() - started > LOGIN_MINUTES * 60:
        return redirect(url_for("access.signin", error="login_again"))
    try:
        token = client.get_access_token(request.url)
    except Exception:
        logger.exception("Upwork login failed")
        return redirect(url_for("access.signin", error="upwork_failed"))

    ours, connected = is_our_account(client), upwork_client.has_valid_token()
    if ours is False or (ours is None and connected):
        # Never let another account replace the bot's login, or see the portal.
        return redirect(url_for("access.signin", error="other_account" if ours is False else "cannot_check"))
    upwork_client.save_token(token)
    logger.info("Upwork login saved.")
    from scheduler import start_scheduler       # not at the top: the scheduler needs heartbeat, which needs us
    start_scheduler()
    if ours is None:
        return redirect(url_for("access.signin", error="connected_only"))
    sign_in()
    return redirect("/")
