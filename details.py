"""
details.py — What the job search leaves out: bids so far, interviews, hires, questions.

Fields are from Upwork's GraphQL docs (marketplaceJobPosting). Opening a job in the portal
loads them once and keeps them; "Refresh" asks again.
"""

import logging
import re
import time

import config
import db
import screening
from upwork_client import execute_graphql, get_client

logger = logging.getLogger(__name__)

_CORE = """
    id
    workFlowState { status }
    content { title description }
    contractTerms {
      contractType experienceLevel personsToHire
      fixedPriceContractTerms { amount { rawValue } }
      hourlyContractTerms { engagementType hourlyBudgetType hourlyBudgetMin hourlyBudgetMax }
    }"""
# Nice to have. Upwork refuses a whole request over one field the app key may not read, so each
# of these can be left out.
_EXTRAS = {
    "skills": "classification { skills { preferredLabel } }",
    "activity": """activityStat {
      applicationsBidStats { avgRateBid { rawValue } minRateBid { rawValue } maxRateBid { rawValue } }
      jobActivity { lastClientActivity invitesSent totalInvitedToInterview totalHired totalOffered }
    }""",
    "questions": "contractorSelection { proposalRequirement { screeningQuestions { question sequenceNumber } } }",
    "client": "clientCompanyPublic { country { name } city timezone }",
}
ASK_AGAIN_AFTER = 3600
_refused: dict[str, float] = {}     # extra -> when Upwork refused it


class _NoPermission(RuntimeError):
    pass


def _money(obj) -> float | None:
    try:
        return float((obj or {}).get("rawValue"))
    except (TypeError, ValueError):
        return None


def _ask(client, job_id: str, parts: list[str]) -> dict:
    query = ("query JobDetails($id: ID!) { marketplaceJobPosting(id: $id) {" + "\n    ".join(parts) + "\n} }")
    result = execute_graphql(client, query, {"id": str(job_id)})
    posting = ((result or {}).get("data") or {}).get("marketplaceJobPosting")
    if not posting:
        errors = "; ".join(str(e.get("message", e)) for e in (result or {}).get("errors") or [])
        kind = _NoPermission if "permissions/scopes" in errors else RuntimeError
        raise kind(errors[:300] or "Upwork doesn't show this job (it may be private or removed).")
    return posting


def fetch(job_id: str) -> dict:
    """The raw posting, without the extras our app key may not read ("no_access" names them).
    Raises RuntimeError with Upwork's message if there is none."""
    client = get_client(config.UPWORK_AGENCY_ORG_ID or None)
    wanted = [name for name in _EXTRAS if time.time() - _refused.get(name, 0) > ASK_AGAIN_AFTER]
    try:
        posting = _ask(client, job_id, [_CORE] + [_EXTRAS[name] for name in wanted])
    except _NoPermission:
        posting = _ask(client, job_id, [_CORE])
        for name in wanted:         # find out which one it was
            try:
                posting.update(_ask(client, job_id, ["id", _EXTRAS[name]]))
            except _NoPermission as exc:
                logger.warning("Upwork's app key can't read a job's %s: %s", name, exc)
                _refused[name] = time.time()
    return {**posting, "no_access": sorted(n for n in _EXTRAS if n in _refused and time.time() - _refused[n] <= ASK_AGAIN_AFTER)}


def summary(posting: dict) -> dict:
    """The parts the job page shows."""
    stats = posting.get("activityStat") or {}
    bids, activity = stats.get("applicationsBidStats") or {}, stats.get("jobActivity") or {}
    terms = posting.get("contractTerms") or {}
    return {
        "status": (posting.get("workFlowState") or {}).get("status"),
        "bid_avg": _money(bids.get("avgRateBid")), "bid_min": _money(bids.get("minRateBid")),
        "bid_max": _money(bids.get("maxRateBid")),
        "invites": activity.get("invitesSent"), "interviewing": activity.get("totalInvitedToInterview"),
        "hired": activity.get("totalHired"), "offered": activity.get("totalOffered"),
        "last_activity": db.utc_iso(activity.get("lastClientActivity")),
        "to_hire": terms.get("personsToHire"),
        "no_access": posting.get("no_access") or [],
        "questions": screening.parse({"data": {"marketplaceJobPosting": posting}}),
    }


def refresh(job_id: str) -> str | None:
    """Load and store a job's details. Returns an error message or None."""
    try:
        db.save_details(job_id, summary(fetch(job_id)))
        return None
    except Exception as exc:
        logger.warning("Could not load details of %s: %s", job_id, exc)
        return str(exc)[:300]


def job_id_from(text: str) -> str | None:
    """The job id in an Upwork link or a pasted id (~02<id>, or the id itself)."""
    match = re.search(r"~0[12](\d{15,20})", text or "") or re.fullmatch(r"\s*(\d{15,20})\s*", text or "")
    return match.group(1) if match else None


def as_search_job(posting: dict) -> dict:
    """A pasted job in the shape the search returns. The client's history isn't in this lookup."""
    terms = posting.get("contractTerms") or {}
    fixed, hourly = terms.get("fixedPriceContractTerms") or {}, terms.get("hourlyContractTerms") or {}
    company, content = posting.get("clientCompanyPublic") or {}, posting.get("content") or {}
    job_id = str(posting["id"])
    return {
        "id": job_id, "ciphertext": f"~02{job_id}", "added_by_hand": True,
        "title": content.get("title") or "", "description": content.get("description") or "",
        "experienceLevel": terms.get("experienceLevel"), "engagement": hourly.get("engagementType"),
        "amount": fixed.get("amount") or {"rawValue": "0"}, "hourlyBudgetType": hourly.get("hourlyBudgetType"),
        "hourlyBudgetMin": {"rawValue": str(hourly["hourlyBudgetMin"])} if hourly.get("hourlyBudgetMin") else None,
        "hourlyBudgetMax": {"rawValue": str(hourly["hourlyBudgetMax"])} if hourly.get("hourlyBudgetMax") else None,
        "skills": [{"name": s.get("preferredLabel"), "prettyName": s.get("preferredLabel")}
                   for s in (posting.get("classification") or {}).get("skills") or [] if s.get("preferredLabel")],
        "client": {"location": {"country": (company.get("country") or {}).get("name"), "city": company.get("city")}},
    }
