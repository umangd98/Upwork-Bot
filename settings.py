"""
settings.py — What you can change in the portal, and how the typed values are checked.

Changes are kept in the database as a nested dict of only what differs from filters.yaml;
config.load_filters() lays them on top. "Reset" simply drops them.
"""

import config
import countries
import db


class Field:
    def __init__(self, path: str, label: str, kind: str, help: str = "", low: float = 0, high: float = 1e9,
                 unit: str = "", scale: float = 1):
        self.path, self.label, self.kind, self.help = path, label, kind, help
        self.low, self.high, self.unit, self.scale = low, high, unit, scale
        self.name = path.replace(".", "-")

    def shown(self, filters: dict):
        value = filters
        for key in self.path.split("."):
            value = (value or {}).get(key)
        if self.kind == "list":
            return "\n".join(value or [])
        if self.kind == "number" and value is not None:
            value = round(float(value) * self.scale, 4)
            return int(value) if value == int(value) else value
        return value

    def parse(self, form):
        """The typed value. Raises ValueError with a message for the person."""
        if self.kind == "switch":
            return form.get(self.name) == "on"
        text = (form.get(self.name) or "").strip()
        if self.kind == "list":
            return list(dict.fromkeys(line.strip() for line in text.replace(",", "\n").splitlines() if line.strip()))
        if self.kind == "text":
            if not text:
                raise ValueError(f"{self.label}: this can't be empty.")
            return text
        try:
            number = float(text.replace(",", "") or 0)
        except ValueError:
            raise ValueError(f"{self.label}: '{text}' isn't a number.") from None
        if not self.low <= number <= self.high:
            raise ValueError(f"{self.label}: use a number from {self.low:g} to {self.high:g}.")
        number /= self.scale
        return int(number) if number == int(number) else number


FILTERS = [
    ("What to search for", [
        Field("keywords", "Search words", "text",
              'Upwork search syntax: OR between terms, quotes around phrases, such as "AI agent" OR n8n.'),
        Field("days_posted", "Posted in the last", "number", low=1, high=30, unit="days"),
    ]),
    ("Pay", [
        Field("budget_min", "Lowest fixed budget", "number", unit="$"),
        Field("hourly_rate_min", "Lowest top rate for hourly jobs", "number", unit="$/hr", high=1000),
        Field("allow_unstated_rate", "Include hourly jobs where the client didn't set a rate", "switch",
              "Also covers the range Upwork fills in by itself."),
    ]),
    ("Client", [
        Field("locations", "Countries", "list", "One per line. Leave empty for any country."),
        Field("min_total_spend", "Has spent at least", "number", unit="$"),
        Field("min_hire_rate", "Hires on at least", "number", "Share of their job posts that led to a hire.",
              high=100, unit="%", scale=100),
        Field("min_reviews", "Has at least", "number", unit="reviews", high=1000),
        Field("min_rating", "Lowest rating", "number", unit="of 5", high=5,
              help="Clients nobody has rated yet are judged by the reviews rule only."),
        Field("verified_payment_only", "Payment method must be verified", "switch"),
        Field("scoring.new_client_bet.enabled", "Give brand-new clients a chance", "switch",
              "Skips the history rules for a client with no history, if the job is well paid or described in detail."),
    ]),
    ("Fit", [
        Field("scoring.min_score", "Lowest fit score", "number", "0 to 100, from topic, pay, client and competition.",
              high=100),
        Field("scoring.crowded_penalty", "Points lost for a crowded job", "number",
              "Taken off when more than 20 people have applied.", high=50),
    ]),
    ("Letters and sending", [
        Field("apply.hourly_bid", "Hourly bid", "number", "Never above the job's top rate.", low=5, high=500, unit="$/hr"),
        Field("apply.max_boost", "Largest boost on one proposal", "number",
              "Stops a typing mistake from spending too much. Only you place boosts, auto-apply never does.",
              high=1000, unit="Connects"),
        Field("apply.daily_cap", "Most proposals the bot sends in 24 hours", "number", low=1, high=50),
        Field("apply.max_drafts_per_day", "Most letters the bot writes in 24 hours", "number",
              "Each one costs a little on your Anthropic account. Letters you ask for don't count.", high=200),
    ]),
]

AUTO = [
    Field("apply.auto_below_budget", "Fixed jobs under", "number", "Larger ones always wait for you.", unit="$",
          high=3000),
    Field("apply.auto.min_score", "Fit score of at least", "number", high=100),
    Field("apply.auto.max_applicants", "No more applicants than", "number", "0 for no limit.", high=1000),
    Field("apply.auto.min_client_spend", "Client has spent at least", "number", unit="$"),
    Field("apply.auto.keep_connects", "Stop when Connects fall below", "number", "0 for no limit.", high=100000),
]


def read(fields: list[Field], form) -> tuple[dict, list[str]]:
    """(nested changes, problems) from a submitted form."""
    changes, problems = {}, []
    for field in fields:
        try:
            value = field.parse(form)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        if field.path == "locations":
            value = [countries.normalize(c) for c in value]
        _put(changes, field.path, value)
    return changes, problems


def filter_fields() -> list[Field]:
    return [f for _, fields in FILTERS for f in fields]


def _put(target: dict, path: str, value) -> None:
    *parents, last = path.split(".")
    for key in parents:
        target = target.setdefault(key, {})
    target[last] = value


def saved() -> dict:
    return db.get_setting("filters") or {}


def save(changes: dict) -> None:
    db.set_setting("filters", config._merge(saved(), changes))


def reset(fields: list[Field]) -> None:
    """Back to filters.yaml for these fields."""
    current = saved()
    for field in fields:
        *parents, last = field.path.split(".")
        target = current
        for key in parents:
            target = target.get(key) or {}
        target.pop(last, None)
    db.set_setting("filters", current)
