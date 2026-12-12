"""
screening.py — Upwork's screening questions: the ones the client set up as separate fields
on the job (questions written inside the post text are found while drafting the letter).

Fields confirmed in Upwork's GraphQL docs: marketplaceJobPosting.contractorSelection
.proposalRequirement.screeningQuestions{question, sequenceNumber}.
"""

import logging

import config
from upwork_client import execute_graphql, get_client

logger = logging.getLogger(__name__)

_QUERY = """
query JobQuestions($id: ID!) {
  marketplaceJobPosting(id: $id) {
    contractorSelection { proposalRequirement { screeningQuestions { question sequenceNumber } } }
  }
}
"""


def parse(result: dict) -> list[str]:
    node = ((result or {}).get("data") or {}).get("marketplaceJobPosting") or {}
    requirement = (node.get("contractorSelection") or {}).get("proposalRequirement") or {}
    rows = [r for r in requirement.get("screeningQuestions") or [] if (r or {}).get("question")]
    rows.sort(key=lambda r: r.get("sequenceNumber") or 0)
    return [r["question"].strip() for r in rows]


def fetch(job_id: str) -> list[str] | None:
    """The job's questions in order, [] if it has none, None if Upwork couldn't tell us."""
    try:
        result = execute_graphql(get_client(config.UPWORK_AGENCY_ORG_ID or None), _QUERY, {"id": str(job_id)})
    except Exception:
        logger.exception("Could not read screening questions for %s.", job_id)
        return None
    if not result or result.get("errors"):
        logger.warning("Upwork refused the screening question lookup for %s: %s",
                       job_id, str((result or {}).get("errors"))[:250])
        return None
    return parse(result)
