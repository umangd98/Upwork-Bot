"""
filters.py — Builds the GraphQL query, paginates through results,
and applies post-filters that the API can't handle natively.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import config
import countries
import db
import scoring
from upwork_client import execute_graphql, get_client

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# GraphQL query for marketplaceJobPostingsSearch
# ---------------------------------------------------------------------------

# Response fragment — the fields we want for each job
_RESPONSE_FIELDS = """
    totalCount
    edges {
      node {
        id title description ciphertext publishedDateTime createdDateTime
        experienceLevel totalApplicants duration durationLabel engagement
        hourlyBudgetType
        amount { rawValue currency displayValue }
        hourlyBudgetMin { rawValue currency displayValue }
        hourlyBudgetMax { rawValue currency displayValue }
        skills { name prettyName }
        client {
          totalHires totalPostedJobs
          totalSpent { rawValue currency displayValue }
          totalReviews totalFeedback verificationStatus
          location { city country }
        }
      }
      cursor
    }
    pageInfo { endCursor hasNextPage }
"""


# ---------------------------------------------------------------------------
# Build the inline GraphQL query with all filters embedded
# ---------------------------------------------------------------------------

def _gql_value(v: Any) -> str:
    """Convert a Python value to a GraphQL inline literal."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, str):
        # Escape quotes in strings
        escaped = v.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    if isinstance(v, dict):
        inner = ", ".join(f"{k}: {_gql_value(val)}" for k, val in v.items())
        return f"{{ {inner} }}"
    if isinstance(v, (list, tuple)):
        inner = ", ".join(_gql_value(item) for item in v)
        return f"[{inner}]"
    return str(v)


def _build_inline_filter(filters: dict, offset: str = "0", wide: bool = True) -> str:
    """
    Build the complete inline filter block for the GraphQL query.

    We inline everything (including pagination) because the Upwork API
    returns a 500 error when pagination_eq is passed via variables.

    `wide` leaves budget, rate and country to evaluate(), so the portal can show the jobs
    those rules turn down. That needs newest-first results; without them we ask Upwork to
    narrow the search itself, or the few pages we read would be mostly old, unwanted jobs.
    """
    parts: list[str] = []

    # Keywords
    if filters["keywords"]:
        parts.append(f'searchExpression_eq: {_gql_value(filters["keywords"])}')

    # Skills (OR logic)
    if filters["skills"]:
        skill_expr = ",".join(filters["skills"])
        parts.append(f'skillExpression_eq: {_gql_value(skill_expr)}')

    # Experience level
    level = filters["experience_level"].upper()
    if level in ("ENTRY_LEVEL", "INTERMEDIATE", "EXPERT"):
        parts.append(f"experienceLevel_eq: {level}")

    # Contract type
    jtype = filters["job_type"].upper()
    if jtype in ("HOURLY", "FIXED_PRICE"):
        parts.append(f"jobType_eq: {jtype}")

    # Budget range
    b_min = None if wide else filters["budget_min"]
    b_max = None if wide else filters["budget_max"]
    if b_min is not None or b_max is not None:
        r_parts = []
        if b_min is not None:
            r_parts.append(f"rangeStart: {int(b_min)}")
        if b_max is not None:
            r_parts.append(f"rangeEnd: {int(b_max)}")
        parts.append(f"budgetRange_eq: {{ {', '.join(r_parts)} }}")

    # Hourly rate range
    h_min = None if wide else filters["hourly_rate_min"]
    h_max = None if wide else filters["hourly_rate_max"]
    if h_min is not None or h_max is not None:
        r_parts = []
        if h_min is not None:
            r_parts.append(f"rangeStart: {int(h_min)}")
        if h_max is not None:
            r_parts.append(f"rangeEnd: {int(h_max)}")
        parts.append(f"hourlyRate_eq: {{ {', '.join(r_parts)} }}")

    # Verified payment
    if filters["verified_payment_only"]:
        parts.append("verifiedPaymentOnly_eq: true")

    # Client locations (country/city, OR logic)
    if filters["locations"] and not wide:
        loc_list = ", ".join(_gql_value(loc) for loc in filters["locations"])
        parts.append(f"locations_any: [{loc_list}]")

    # Pagination (inlined to avoid the variables bug)
    page_size = filters["page_size"]
    parts.append(f'pagination_eq: {{ after: "{offset}", first: {page_size} }}')

    return ", ".join(parts)


def _build_search_query(filters: dict, offset: str = "0", newest_first: bool = True) -> str:
    """Build the complete GraphQL query with all filters inlined."""
    sort = "    sortAttributes: [{ field: RECENCY }]\n" if newest_first else ""
    filter_block = _build_inline_filter(filters, offset, wide=newest_first)
    return (
        "query {\n"
        "  marketplaceJobPostingsSearch(\n"
        f"    marketPlaceJobFilter: {{ {filter_block} }}\n"
        "    searchType: USER_JOBS_SEARCH\n"
        f"{sort}"
        "  ) {\n"
        f"    {_RESPONSE_FIELDS}\n"
        "  }\n"
        "}"
    )


# ---------------------------------------------------------------------------
# Our own rules, checked here so the portal can show what was turned down and why
# ---------------------------------------------------------------------------

# code -> short name, in the order the portal lists them
BLOCKER_NAMES = {
    "country": "Country", "unverified": "Payment not verified", "budget": "Fixed budget too low",
    "rate": "Hourly rate too low", "no_rate": "No rate given", "age": "Too old", "hire_rate": "Low hire rate",
    "spend": "Spent too little", "reviews": "Too few reviews", "rating": "Low rating", "score": "Low fit score",
}


def _block(code: str, text: str) -> dict:
    return {"code": code, "text": text}


def _listing_blockers(job: dict, filters: dict) -> list[dict]:
    """Country, payment and budget."""
    out = []
    client = job.get("client") or {}
    allowed = {countries.normalize(c) for c in filters.get("locations") or []}
    location = client.get("location") or {}
    country = countries.normalize(location.get("country"))
    if allowed and country and country not in allowed and location.get("city") not in allowed:
        out.append(_block("country", f"Client is in {country}"))
    status = client.get("verificationStatus")
    if filters.get("verified_payment_only") and status and status != "VERIFIED":
        out.append(_block("unverified", "Payment method not verified"))

    fixed, (low, high) = scoring.fixed_budget(job), scoring.hourly_range(job)
    top = high if high is not None else low
    floor, ceiling = filters.get("budget_min"), filters.get("budget_max")
    if fixed is not None:
        if floor and fixed < float(floor):
            out.append(_block("budget", f"Budget ${fixed:,.0f} is under ${float(floor):,.0f}"))
        if ceiling and fixed > float(ceiling):
            out.append(_block("budget", f"Budget ${fixed:,.0f} is over ${float(ceiling):,.0f}"))
        return out
    floor, ceiling = filters.get("hourly_rate_min"), filters.get("hourly_rate_max")
    if scoring.rate_unstated(job):
        if floor and not filters.get("allow_unstated_rate"):
            out.append(_block("no_rate", "The client didn't set a rate"))
    elif floor and top < float(floor):
        out.append(_block("rate", f"Pays up to ${top:g}/hr, under ${float(floor):g}"))
    elif ceiling and (low or 0) > float(ceiling):
        out.append(_block("rate", f"Starts at ${low:g}/hr, over ${float(ceiling):g}"))
    return out


def _client_blockers(job: dict, filters: dict) -> list[dict]:
    """Age of the post and the client's history."""
    out = []
    client = job.get("client") or {}
    days = filters.get("days_posted")
    published = db.utc_iso(job.get("publishedDateTime") or job.get("createdDateTime"))
    if days and days > 0 and published:
        if datetime.fromisoformat(published) < datetime.now(timezone.utc) - timedelta(days=days):
            out.append(_block("age", f"Posted more than {days:g} days ago"))

    spent = float((client.get("totalSpent") or {}).get("rawValue") or 0)
    reviews, rating = client.get("totalReviews") or 0, float(client.get("totalFeedback") or 0)
    if not spent and not reviews and scoring.is_credible_new_client(job, filters.get("scoring")):
        return out      # no history to judge, but the job looks real: worth a bet

    least_rate, least_spend, least_reviews, least_rating = (
        filters.get(k) or 0 for k in ("min_hire_rate", "min_total_spend", "min_reviews", "min_rating"))
    hires, posted = client.get("totalHires") or 0, client.get("totalPostedJobs") or 0
    rate = min(1, hires / posted) if posted else 0
    if least_rate > 0 and rate < least_rate:
        out.append(_block("hire_rate", f"Hires on {rate:.0%} of posts, under {least_rate:.0%}"))
    if spent < least_spend:
        out.append(_block("spend", f"Client has spent ${spent:,.0f}, under ${least_spend:,.0f}"))
    if reviews < least_reviews:
        out.append(_block("reviews", f"Client has {reviews} reviews, under {least_reviews}"))
    # A client nobody has rated yet isn't a badly rated one.
    if reviews and rating < least_rating:
        out.append(_block("rating", f"Rated {rating:.1f}, under {least_rating:g}"))
    return out


def _passes_post_filters(job: dict, filters: dict) -> bool:
    """Return True if the job's age and client history pass."""
    return not _client_blockers(job, filters)


def evaluate(job: dict, filters: dict) -> dict:
    """Add fit_score, fit_reasons, blockers (why it doesn't pass; empty = it does) and job_url."""
    job["fit_score"], job["fit_reasons"] = scoring.score_job(job, filters.get("scoring"))
    job["blockers"] = _listing_blockers(job, filters) + _client_blockers(job, filters)
    need = (filters.get("scoring") or {}).get("min_score", 0)
    if job["fit_score"] < need:
        job["blockers"].append(_block("score", f"Fit score {job['fit_score']}, under {need}"))
    cipher = (job.get("ciphertext") or "").lstrip("~")
    job["job_url"] = f"https://www.upwork.com/jobs/~{cipher}" if cipher else job.get("job_url") or ""
    return job


# ---------------------------------------------------------------------------
# Main search function
# ---------------------------------------------------------------------------

class SearchError(RuntimeError):
    """The first page of the job search failed (expired login, API error ...)."""


def _first_page(client, filters: dict) -> tuple[dict, bool]:
    """(first page, newest_first). If Upwork refuses the sorted search, ask again unsorted:
    an unsorted search beats none."""
    try:
        result = execute_graphql(client, _build_search_query(filters), {})
        data = ((result or {}).get("data") or {}).get("marketplaceJobPostingsSearch")
        if data or not (result or {}).get("errors"):
            return result, True
        logger.warning("Sorted search refused, trying without sorting: %s", result["errors"])
    except Exception as exc:
        logger.warning("Sorted search failed, trying without sorting: %s", exc)
    return execute_graphql(client, _build_search_query(filters, newest_first=False), {}), False


MAX_PAGES = 5   # safety cap, so newest first matters: later results are never read


def search_all() -> list[dict]:
    """Every job the search finds, newest first, each with its score and blockers (see evaluate)."""
    filters = config.load_filters()
    client = get_client()
    found: dict[str, dict] = {}
    offset, newest_first = "0", True

    for page in range(1, MAX_PAGES + 1):
        logger.info("Fetching page %d (offset=%s) …", page, offset)
        try:
            if page == 1:
                result, newest_first = _first_page(client, filters)
            else:
                result = execute_graphql(client, _build_search_query(filters, offset, newest_first), {})
        except Exception as exc:
            logger.exception("GraphQL request failed on page %d", page)
            if page == 1:
                raise SearchError(f"Job search request failed: {exc}") from exc
            break

        data = ((result or {}).get("data") or {}).get("marketplaceJobPostingsSearch") or {}
        nodes = [n for n in ((e or {}).get("node") for e in data.get("edges") or []) if n and n.get("id")]
        if result and result.get("errors"):
            logger.warning("GraphQL errors: %s", result["errors"])
            if page == 1 and not nodes:
                msgs = "; ".join(str(e.get("message", e)) for e in result["errors"])[:300]
                raise SearchError(f"Upwork rejected the job search: {msgs}")
        logger.info("Page %d: received %d jobs (total available: %s)", page, len(nodes), data.get("totalCount", "?"))

        for node in nodes:
            found.setdefault(str(node["id"]), evaluate(node, filters))
        page_info = data.get("pageInfo") or {}
        offset = page_info.get("endCursor")
        if not page_info.get("hasNextPage") or not offset:
            break
        if newest_first and nodes and len(db.known_jobs([str(n["id"]) for n in nodes])) == len(nodes):
            break   # newest first, and we know this whole page: the rest is older still

    jobs = list(found.values())
    logger.info("Search complete: %d job(s), %d passed all filters.", len(jobs), sum(not j["blockers"] for j in jobs))
    return jobs


def search_jobs() -> list[dict]:
    """The jobs that pass every filter."""
    return [j for j in search_all() if not j["blockers"]]
