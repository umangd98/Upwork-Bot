"""
looms.py — Picks one pre-recorded Loom for a proposal.

`looms:` in filters.yaml holds each video: its link, what it shows, which jobs it suits.
A video without a valid link is never offered to the model. Every letter gets one: if the
model doesn't choose, the first in the list is used, and you are told when none is a close match.

The model only names a video key and writes the sentence that introduces it; the link
itself is always added here, so it can never be invented or changed by a job post.
"""

import logging
import re

logger = logging.getLogger(__name__)

LINK_WITHIN = 180   # the whole link must sit inside the letter's first 180 characters
DEFAULT_LINE = "Hey there, here's a short video of something we've worked on"
_LINK = re.compile(r"https://www\.loom\.com/share/[0-9a-f]{32}")

_INSTRUCTIONS = """
--- VIDEOS ---
We have ready-made walkthrough videos and EVERY letter links one. Add three more keys to the JSON:
  "loom": the key of the ONE video below closest to this client's problem, never null,
  "loom_line": one short sentence that introduces it,
  "loom_gap": "" if the client would see their own situation in that video. If none of them is
              really close, a few words on what a better video would show, such as
              "a CRM being set up from scratch". This is a note for us, not for the client.
Choosing: match the problem, not just the industry or the tool. For a general AI, agent or
automation job pick one where AI does the work and a person checks it. When nothing is close,
still pick the nearest, and let loom_line say plainly what the video shows. Don't call it
similar or related to their project when it isn't.
loom_line is the very first line of the letter, and the link is added straight after it. Keep it
under 110 characters INCLUDING any greeting or "start with the word X" the post asks for. Name
their problem in plain words and lead into the video. Then cover_letter carries on below the
link: no second greeting, and don't repeat the line. The video was NOT recorded for this
client, so never say or hint that it was. Describe it only as below, and claim no results or status that isn't written there. This also applies to
projects the guide says not to claim: you may introduce the video, but keep that project
out of the letter itself. No link and no colon at the end; the link is added for you.
Do not mention a video or a link inside cover_letter.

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


def chosen(key, filters: dict) -> str | None:
    """The key as it is in filters.yaml, or None if the model didn't name a video we have."""
    key = key.strip().lower() if isinstance(key, str) else None
    return key if key in available(filters) else None


def fallback(filters: dict) -> str | None:
    """The first video in filters.yaml, for when the model names none."""
    return next(iter(available(filters)), None)


def instructions(filters: dict) -> str:
    """Extra system-prompt text, or "" when there are no videos to offer."""
    videos = available(filters)
    if not videos:
        return ""
    return _INSTRUCTIONS + "\n".join(
        f"- {key}: {info['shows']} Good for: {info['good_for']}" for key, info in videos.items())


def max_line(url: str) -> int:
    return LINK_WITHIN - len(url) - 2


def add_to_letter(letter: str, key, line, filters: dict) -> str:
    """Open the letter with the intro line and the link, inside the first 180 characters."""
    video = available(filters).get(key) if isinstance(key, str) else None
    if not video or not letter:
        return letter
    line = line.strip().rstrip(" .:") if isinstance(line, str) else ""
    if (not line or len(line) > max_line(video["url"]) or "\n" in line
            or re.search(r"https?:|www\.|loom\.com", line)):
        line = DEFAULT_LINE
    return f"{line}: {video['url']}\n\n{letter}"
