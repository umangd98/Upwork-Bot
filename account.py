"""
account.py — Our own proposals and Connects, copied from Upwork for the portal.

Everything here is read-only and best effort: if Upwork refuses a lookup, the portal shows
why and keeps the last good copy.

Connects need the app key permission "Ad Credits and Connects Information - Read-Only
Access". What a single job costs to apply to is not in Upwork's API.
"""

import logging
from datetime import datetime, timedelta, timezone

import applied_jobs
import config
import db
from upwork_client import execute_graphql, get_client

logger = logging.getLogger(__name__)

PAGE = applied_jobs.SAFE_PAGE
MAX_PAGES = 8       # per status, so at most 200 proposals each
HISTORY_PAGES = 12  # of the Connects history
# Vendor-proposal status -> what it means for us
STATUS_LABELS = {
    "Accepted": "Sent", "Pending": "Sent", "Activated": "In conversation", "Offered": "Offer received",
    "Hired": "Hired", "Declined": "Declined", "Withdrawn": "Withdrawn", "Archived": "Job closed",
}

_PROPOSALS = """
query Proposals($filter: VendorProposalFilter!, $sort: VendorProposalSortAttribute!, $pagination: Pagination!) {
  vendorProposals(filter: $filter, sortAttribute: $sort, pagination: $pagination) {
    edges { node {
      id viewedByClient proposalCoverLetter%s
      marketplaceJobPosting { id content { title } }
      terms { chargeRate { rawValue } connectsBid }
      auditDetails { createdDateTime { rawValue } }
    } }
    pageInfo { endCursor hasNextPage }
  }
}
"""

# Our answers to the client's questions, to learn from (memory.py). Upwork refuses the whole request
# if the app key may not read a field, so this one is left out when that happens.
_ANSWERS = " questionsAnswers { question answer }"
_answers_refused = False

_BALANCE = "query { connectsSummary { connectsBalance connectsBalanceFree connectsBalancePaid } }"

_HISTORY = """
query ConnectsHistory($filter: ConnectUsageFilter!, $pagination: Pagination!) {
  connectUsageHistory(filter: $filter, pagination: $pagination) {
    transactions { amount { rawValue } createdDateTime transactionType reason jobPost { jobId jobTitle } }
    pageInfo { endCursor }
  }
}
"""


def _client():
    return get_client(config.UPWORK_AGENCY_ORG_ID or None)


def _data(result: dict, field: str) -> dict:
    """The field's data, or an error with Upwork's own words."""
    data = ((result or {}).get("data") or {}).get(field)
    if data is None:
        errors = "; ".join(str(e.get("message") or e) for e in (result or {}).get("errors") or [])
        logger.warning("No %s from Upwork: %s", field, str(result)[:500])
        raise RuntimeError(errors[:300] or f"Upwork sent no data ({field}).")
    return data


def _number(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _result(name: str, error: str | None, **extra) -> None:
    db.set_setting(name, {**(db.get_setting(name) or {}), **extra, "error": error,
                          "checked_at": datetime.now(timezone.utc).isoformat()})


def _proposals_page(client, variables: dict) -> dict:
    global _answers_refused
    if not _answers_refused:
        try:
            return _data(execute_graphql(client, _PROPOSALS % _ANSWERS, variables), "vendorProposals")
        except RuntimeError as exc:
            first = exc
    data = _data(execute_graphql(client, _PROPOSALS % "", variables), "vendorProposals")
    if not _answers_refused:    # it works without them, so they were the problem
        logger.warning("Upwork won't share our answers to clients' questions: %s", first)
        _answers_refused = True
    return data


def parse_proposal(node: dict, status: str) -> dict:
    job, terms = node.get("marketplaceJobPosting") or {}, node.get("terms") or {}
    millis = _number(((node.get("auditDetails") or {}).get("createdDateTime") or {}).get("rawValue"))
    return {
        "proposal_id": str(node["id"]), "job_id": str(job.get("id") or ""), "status": status,
        "title": (job.get("content") or {}).get("title") or "(untitled)",
        "rate": _number((terms.get("chargeRate") or {}).get("rawValue")), "boost": terms.get("connectsBid"),
        "viewed": node.get("viewedByClient"), "letter": node.get("proposalCoverLetter"),
        "answers": [{"question": a.get("question") or "", "answer": a.get("answer") or ""}
                    for a in node.get("questionsAnswers") or [] if a] if "questionsAnswers" in node else None,
        "sent_at": datetime.fromtimestamp(millis / 1000, timezone.utc).isoformat() if millis else None,
    }


def sync_proposals() -> str | None:
    """Copy our proposals into the database. Returns an error message or None."""
    error = None
    try:
        client = _client()
        for status in STATUS_LABELS:
            cursor = None
            for _ in range(MAX_PAGES):
                data = _proposals_page(client, {
                    "filter": {**applied_jobs._base_filter(), "status_eq": status}, "sort": applied_jobs.SORT,
                    "pagination": {"first": PAGE, **({"after": cursor} if cursor else {})}})
                db.save_proposals([parse_proposal(e["node"], status) for e in data.get("edges") or []
                                   if (e or {}).get("node")])
                info = data.get("pageInfo") or {}
                cursor = info.get("endCursor")
                if not info.get("hasNextPage") or not cursor:
                    break
    except Exception as exc:
        logger.warning("Could not copy proposals from Upwork: %s", exc)
        error = str(exc)[:300]
    _result("proposals_sync", error)
    return error


def sync_connects(days: int = 30) -> str | None:
    """Store the Connects balance and recent use. Returns an error message or None."""
    try:
        client = _client()
        data = _data(execute_graphql(client, _BALANCE, {}), "connectsSummary")
        _result("connects", None, balance=data.get("connectsBalance"), free=data.get("connectsBalanceFree"),
                paid=data.get("connectsBalancePaid"))
    except Exception as exc:
        logger.warning("Could not read the Connects balance: %s", exc)
        _result("connects", str(exc)[:300])
        return str(exc)[:300]
    try:
        now = datetime.now(timezone.utc)
        stamp = "%Y-%m-%dT%H:%M:%S.000Z"
        found, cursor = [], None
        for _ in range(HISTORY_PAGES):
            data = _data(execute_graphql(client, _HISTORY, {
                "filter": {"searchDateRange": {"rangeStart": (now - timedelta(days=days)).strftime(stamp),
                                               "rangeEnd": now.strftime(stamp)}},
                "pagination": {"first": PAGE, **({"after": cursor} if cursor else {})}}), "connectUsageHistory")
            found += data.get("transactions") or []
            # hasNextPage is false here even when there is more, so go by the cursor.
            last, cursor = cursor, (data.get("pageInfo") or {}).get("endCursor")
            if not data.get("transactions") or not cursor or cursor == last:
                break
        rows = [{"amount": _number((t.get("amount") or {}).get("rawValue")), "at": db.utc_iso(t.get("createdDateTime")),
                 "type": t.get("transactionType"), "reason": t.get("reason"),
                 "job_id": (t.get("jobPost") or {}).get("jobId"), "title": (t.get("jobPost") or {}).get("jobTitle")}
                for t in found]
        _result("connects", None, history=rows, history_error=None)
    except Exception as exc:
        logger.warning("Could not read the Connects history: %s", exc)
        _result("connects", None, history_error=str(exc)[:300])
    return None
