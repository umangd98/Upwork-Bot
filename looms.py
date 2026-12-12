"""
looms.py — Picks one pre-recorded Loom for a proposal.

`looms:` in filters.yaml holds each video: its link, what it shows, which jobs it suits.
A video without a valid link is never offered to the model.

The model only names a video key and writes the sentence that introduces it; the link
itself is always added here, so it can never be invented or changed by a job post.
"""

import logging
import re

logger = logging.getLogger(__name__)

MAX_LETTER = 5000   # Upwork's cover-letter limit
MAX_LINE = 300
DEFAULT_LINE = "Here's a short video of something similar we worked on"
_LINK = re.compile(r"https://www\.loom\.com/share/[0-9a-f]{32}")

_INSTRUCTIONS = """
--- VIDEOS ---
We have ready-made walkthrough videos. Add two more keys to the JSON object:
  "loom": the key of the ONE video below closest to this client's problem, or null,
  "loom_line": one short sentence that introduces it
Choosing: match the problem, not just the industry or the tool. A near match is fine if
the client would see their own situation in it. Use null when the link would be a stretch.
loom_line: say what the video shows and why it relates to their job, in the letter's voice.
It was NOT recorded for this client, so never say or hint that it was. Describe it only as
below, and claim no results or status that isn't written there. This also applies to
projects the guide says not to claim: you may introduce the video, but keep that project
out of the letter itself. No link and no colon at the end; the link is added for you.
Do not mention a video or a link inside cover_letter.
Keep the letter's opening paragraph to one or two sentences; the video goes right after it.

Videos:
"""


def available(filters: dict) -> dict[str, dict]:
    """Videos from filters.yaml that have a valid Loom link."""
    found = {}
    for key, info in (filters.get("looms") or {}).items():
        if _LINK.fullmatch(str(info.get("url") or "")):
            found[key] = info
        else:
            logger.warning("Loom '%s' has no valid https://www.loom.com/share/<id> url; skipping it.", key)
    return found


def instructions(filters: dict) -> str:
    """Extra system-prompt text, or "" when there are no videos to offer."""
    videos = available(filters)
    if not videos:
        return ""
    return _INSTRUCTIONS + "\n".join(
        f"- {key}: {info['shows']} Good for: {info['good_for']}" for key, info in videos.items())


def add_to_letter(letter: str, key, line, filters: dict) -> str:
    """Put the intro sentence and link after the opening paragraph."""
    video = available(filters).get(key) if isinstance(key, str) else None
    if not video or not letter:
        return letter
    line = line.strip().rstrip(" .:") if isinstance(line, str) else ""
    if not line or len(line) > MAX_LINE or "\n" in line or re.search(r"https?:|www\.|loom\.com", line):
        line = DEFAULT_LINE
    paragraphs = re.split(r"\n\s*\n", letter)
    # A greeting or a "start with the word X" line is not the opening paragraph.
    at = next((i for i, p in enumerate(paragraphs) if len(p.strip()) > 50), len(paragraphs) - 1)
    paragraphs.insert(at + 1, f"{line}: {video['url']}")
    result = "\n\n".join(paragraphs)
    return result if len(result) <= MAX_LETTER else letter
