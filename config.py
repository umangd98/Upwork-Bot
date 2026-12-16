"""
config.py — Loads environment variables and filter configuration.
"""

import os
from urllib.parse import urlsplit

import yaml
from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------
load_dotenv()

UPWORK_CLIENT_ID: str = os.getenv("UPWORK_CLIENT_ID", "")
UPWORK_CLIENT_SECRET: str = os.getenv("UPWORK_CLIENT_SECRET", "")
UPWORK_REDIRECT_URI: str = os.getenv("UPWORK_REDIRECT_URI", "http://localhost:9876/callback")
# The bot's own HTTPS address, taken from the login callback it already uses. Slack review
# links point here (see review.py); empty when running locally over http.
_callback = urlsplit(UPWORK_REDIRECT_URI)
PUBLIC_URL: str = f"https://{_callback.netloc}" if _callback.scheme == "https" else ""
WEBHOOK_URL: str = os.getenv("WEBHOOK_URL", "")
AUTH_SERVER_PORT: int = int(os.getenv("AUTH_SERVER_PORT", "9876"))

# Paths
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
TOKEN_FILE = os.path.join(DATA_DIR, "tokens.json")
DB_FILE = os.path.join(DATA_DIR, "jobs.db")
FILTERS_FILE = os.path.join(BASE_DIR, "filters.yaml")
# Postgres address. Empty = a SQLite file in data/, which App Platform wipes on every deploy.
DATABASE_URL: str = os.getenv("DATABASE_URL", "")


def _poll_minutes() -> int:
    """`poll_minutes` in filters.yaml, else the environment variable, else 30."""
    with open(FILTERS_FILE, "r") as f:
        value = (yaml.safe_load(f) or {}).get("poll_minutes")
    return max(1, int(value or os.getenv("POLL_INTERVAL_MINUTES", "30")))


POLL_INTERVAL_MINUTES: int = _poll_minutes()
METRICS_FILE = os.path.join(DATA_DIR, "profile_metrics.json")

# Profile metrics retention (days to keep daily snapshots)
METRICS_RETENTION_DAYS: int = int(os.getenv("METRICS_RETENTION_DAYS", "90"))

# Optional extra way into the portal, next to "Sign in with Upwork" and the Slack link.
DASHBOARD_PASSWORD: str = os.getenv("DASHBOARD_PASSWORD", "")

# n8n posts to Slack for us. The bot sends job events to N8N_WEBHOOK_URL;
# n8n calls back into /api/* (authenticated with BOT_API_SECRET) when you click
# Apply / Skip or save an edited cover letter in Slack.
N8N_WEBHOOK_URL: str = os.getenv("N8N_WEBHOOK_URL", "")
BOT_API_SECRET: str = os.getenv("BOT_API_SECRET", "")

# Cover letters are drafted with the Anthropic API.
ANTHROPIC_API_KEY: str = os.getenv("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL: str = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5")

# Which Upwork account proposals go out under (agency org_uid + the freelancer).
UPWORK_AGENCY_ORG_ID: str = os.getenv("UPWORK_AGENCY_ORG_ID", "")
UPWORK_FREELANCER_ID: str = os.getenv("UPWORK_FREELANCER_ID", "")
# The freelancer's Upwork username (the MCP preview showed it as oDeskUserID).
UPWORK_FREELANCER_ODESK_ID: str = os.getenv("UPWORK_FREELANCER_ODESK_ID", "")

# How approved proposals are submitted:
#   "api": the bot calls Upwork's GraphQL API itself (needs the app key to allow it)
#   "mcp": the bot only queues them; a Claude Code session loop submits them through
#          the Upwork MCP and reports back via POST /api/result/<job_id>.
APPLY_BACKEND: str = os.getenv("APPLY_BACKEND", "api").lower()

# Safety switch. While false, nothing is ever submitted on its own: jobs that WOULD be
# auto-applied wait for your approval instead. The portal's switch, once used, wins over it.
AUTO_APPLY_ENABLED: bool = os.getenv("AUTO_APPLY_ENABLED", "false").lower() == "true"

# Optional private cover-letter context (kept out of git, lives in data/).
LETTER_CONTEXT_FILE = os.path.join(DATA_DIR, "letter_context.md")

# Ensure data directory exists
os.makedirs(DATA_DIR, exist_ok=True)


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------
def _merge(base: dict, changes: dict) -> dict:
    out = dict(base)
    for key, value in changes.items():
        out[key] = _merge(out.get(key) or {}, value) if isinstance(value, dict) else value
    return out


def load_filters(changes: dict | None = None) -> dict:
    """filters.yaml plus what was changed in the portal (or `changes`, to try something out)."""
    with open(FILTERS_FILE, "r") as f:
        raw = yaml.safe_load(f) or {}
    if changes is None:
        import db   # here, because db itself needs this module
        changes = db.get_setting("filters") or {}
    raw = _merge(raw, changes)

    return {
        # API-side filters
        "keywords": raw.get("keywords", "") or "",
        "skills": raw.get("skills") or [],
        "experience_level": raw.get("experience_level", "") or "",
        "job_type": raw.get("job_type", "") or "",
        "budget_min": raw.get("budget_min"),
        "budget_max": raw.get("budget_max"),
        "hourly_rate_min": raw.get("hourly_rate_min"),
        "hourly_rate_max": raw.get("hourly_rate_max"),
        "verified_payment_only": raw.get("verified_payment_only", True),
        "locations": raw.get("locations") or [],
        "days_posted": raw.get("days_posted", 3),
        # Post-filters
        "min_hire_rate": float(raw.get("min_hire_rate", 0)),
        "min_total_spend": float(raw.get("min_total_spend", 0)),
        "min_reviews": int(raw.get("min_reviews", 0)),
        "min_rating": float(raw.get("min_rating", 0)),
        # Hourly jobs that name no rate, or only show the range Upwork fills in by default
        "allow_unstated_rate": bool(raw.get("allow_unstated_rate", False)),
        # Fit scoring (see scoring.py)
        "scoring": {**(raw.get("scoring") or {}), "ignore_default_rate": bool(raw.get("allow_unstated_rate", False))},
        # Apply rules
        "apply": raw.get("apply") or {},
        # Pre-recorded videos (see looms.py)
        "looms": raw.get("looms") or {},
        # Pagination
        "page_size": min(int(raw.get("page_size", 50)), 50),
    }
