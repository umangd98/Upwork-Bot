"""
dashboard.py — The web app: portal, sign-in, Slack review links and the JSON API.

It runs from the start, also before the bot is connected to Upwork, so signing in there and
opening the portal happen on the same address.
"""

import logging
from datetime import timedelta

from flask import Flask, flash, redirect, render_template, request, url_for
from werkzeug.middleware.proxy_fix import ProxyFix

import access
import config
import profile_metrics
from api_routes import api as api_blueprint
from portal import portal as portal_blueprint
from review import review as review_blueprint

logger = logging.getLogger(__name__)

app = Flask(__name__)
# Trust the X-Forwarded-Proto header from App Platform's load balancer so
# that Flask constructs https:// redirect URLs instead of http://.
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
app.config.update(
    SECRET_KEY=access.secret_key(), PERMANENT_SESSION_LIFETIME=timedelta(days=access.SESSION_DAYS),
    SESSION_COOKIE_NAME="portal", SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=config.PUBLIC_URL.startswith("https://"), MAX_CONTENT_LENGTH=1_000_000)
app.register_blueprint(api_blueprint)
app.register_blueprint(review_blueprint)
app.register_blueprint(access.access)
app.register_blueprint(portal_blueprint)


@app.after_request
def _headers(response):
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    if request.endpoint != "static":
        response.headers.setdefault("Cache-Control", "no-store")
    return response


@app.template_filter("money")
def money_filter(val):
    try:
        return f"${float(val['rawValue']):,.2f}"
    except (TypeError, KeyError, ValueError):
        return "unknown"


@app.template_filter("delta")
def delta_filter(val):
    try:
        return f"{float(val):+.4f}"
    except (TypeError, ValueError):
        return "unknown"


@app.get("/metrics")
@access.required
def metrics_view():
    data = profile_metrics._load_metrics()
    return render_template("metrics.html", page="metrics", data=data, snapshot=next(iter(data.get("snapshots", [])), None))


@app.post("/metrics/refresh")
@access.required
def metrics_refresh():
    try:
        profile_metrics.save_metrics(profile_metrics.fetch_profile_metrics())
        flash("Updated from Upwork.")
    except Exception as exc:
        logger.exception("Manual metrics refresh failed.")
        flash(f"Couldn't refresh: {str(exc)[:200]}", "error")
    return redirect(url_for("metrics_view"))


def run_dashboard() -> None:
    logger.info("Portal running on port %d.", config.AUTH_SERVER_PORT)
    app.run(host="0.0.0.0", port=config.AUTH_SERVER_PORT, debug=False, use_reloader=False, threaded=True)
