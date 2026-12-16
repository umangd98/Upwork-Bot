"""
boosts.py — Boosting a proposal: who is in the boosted slots now, and what your own boosts did.

Upwork auctions four slots at the top of the client's list. You pay your full boost if you are
in the top four when the auction closes (7 days, or the first hire), or if the client opens or
answers the proposal while it is boosted. Otherwise the boost comes back.

Upwork's docs don't say how ties are settled, so a place only counts as yours above the bid
that holds it. Boosts are only ever placed by you, never by auto-apply.
"""

import json
import logging
import re

import account
import config
import db
import details
from upwork_client import execute_graphql, get_client

logger = logging.getLogger(__name__)

SLOTS = 4
TALKING = ("Activated", "Offered", "Hired")

_QUERY = "query Boosts($jobId: ID!) { bidsForJob(jobId: $jobId) { bids { amount createdTime } } }"


def fetch(job_id: str) -> list[int]:
    """The highest boosts on a job right now, highest first. Raises with Upwork's own words."""
    data = account._data(execute_graphql(get_client(config.UPWORK_AGENCY_ORG_ID or None), _QUERY,
                                         {"jobId": str(job_id)}), "bidsForJob")
    return sorted((int(b["amount"]) for b in data.get("bids") or [] if (b or {}).get("amount")), reverse=True)[:SLOTS]


def refresh(job_id: str) -> dict:
    """Ask Upwork and keep the answer: {bids, checked_at, error}. An error keeps the last bids."""
    try:
        found = {"bids": fetch(job_id), "checked_at": db._now(), "error": None}
    except Exception as exc:
        logger.warning("Could not read the boosts on %s: %s", job_id, exc)
        found = {**(stored(job_id) or {"bids": None, "checked_at": None}), "error": str(exc)[:300]}
    db.save_boosts(job_id, found)
    return found


def stored(job_id: str) -> dict | None:
    row = db.get_job(job_id)
    return json.loads(row["boosts"]) if row and row.get("boosts") else None


def place(amount: int, bids: list[int]) -> int:
    """The place a new boost would get; above SLOTS means it isn't shown as boosted."""
    return 1 + sum(b >= amount for b in bids)


def problem(job_id: str, amount: int) -> str | None:
    """Why a boost shouldn't go out right now. Checked again at the moment of sending."""
    found = refresh(job_id)
    if found["error"]:
        return ("Nothing was sent, because the current boosts couldn't be checked: "
                f"{found['error']} Try again, or set your boost to 0.")
    if place(amount, found["bids"]) > SLOTS:
        return (f"Nothing was sent. The top boosts are now {', '.join(map(str, found['bids']))}, so {amount} "
                f"wouldn't get a boosted slot. It takes {found['bids'][-1] + 1} or more.")
    return None


# ---------------------------------------------------------------------------
# What happened to the boosts you placed
# ---------------------------------------------------------------------------

def _is_boost(row: dict) -> bool:
    """Reasons look like 'Sponsored proposal auction deposit', or the same as a code."""
    return "auction" in re.sub(r"[_\W]+", " ", (row.get("reason") or "").lower())


def by_job(history: list[dict] | None) -> dict[str, dict]:
    """job id -> {bid, paid} in Connects, from the Connects history. Upwork takes a boost, gives it
    back when the auction closes and charges the winners again, so only the sum says what was paid."""
    out: dict[str, dict] = {}
    for row in history or []:
        job_id = details.job_id_from(str(row.get("job_id") or ""))
        if not job_id or not _is_boost(row):
            continue
        entry, amount = out.setdefault(job_id, {"bid": 0, "paid": 0}), abs(int(row.get("amount") or 0))
        if row.get("type") == "DEBIT":
            entry["bid"], entry["paid"] = max(entry["bid"], amount), entry["paid"] + amount
        else:
            entry["paid"] -= amount
    return {k: v for k, v in out.items() if v["bid"]}     # a refund alone: placed before the history starts


def check_charge(job_id: str, asked: int) -> str:
    """After a boosted proposal went out: what Upwork really took for the boost."""
    error = account.sync_connects()
    data = db.get_setting("connects") or {}
    taken = by_job(data.get("history")).get(job_id, {}).get("bid")
    if error or data.get("history_error") or not taken:
        return f"You asked for a boost of {asked} Connects. Check on Upwork that it went through."
    if taken != asked:
        return f"Upwork took {taken} Connects for the boost, not the {asked} you set. Check it on Upwork."
    return f"Boosted with {taken} Connects."


def results(proposals: list[dict], history: list[dict] | None) -> dict:
    """Boosted and normal proposals side by side."""
    def group(rows):
        n = len(rows)
        opened = sum(bool(r["viewed"]) for r in rows)
        talking, hired = sum(r["status"] in TALKING for r in rows), sum(r["status"] == "Hired" for r in rows)
        return {"sent": n, "opened": opened, "talking": talking, "hired": hired,
                "opened_pct": round(100 * opened / n) if n else None,
                "talking_pct": round(100 * talking / n) if n else None}
    jobs = by_job(history).values()
    return {"boosted": group([p for p in proposals if p["boost"]]),
            "normal": group([p for p in proposals if not p["boost"]]),
            "count": len(jobs), "returned": sum(j["paid"] <= 0 for j in jobs), "paid": sum(j["paid"] for j in jobs)}
