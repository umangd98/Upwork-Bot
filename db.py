"""
db.py — Storage for jobs, proposals, settings and the Upwork login.

By default everything sits in a SQLite file under data/. App Platform wipes that folder on
every deploy, so set DATABASE_URL (any Postgres) to keep it. The same SQL runs on both:
placeholders are written as `?`, and only syntax both databases accept is used.
"""

import json
import logging
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone

import config

logger = logging.getLogger(__name__)

_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS notified_jobs (
    job_id      TEXT PRIMARY KEY,
    notified_at TEXT NOT NULL
)""",
    "CREATE INDEX IF NOT EXISTS idx_notified_at ON notified_jobs (notified_at)",
    """CREATE TABLE IF NOT EXISTS applications (
    job_id      TEXT PRIMARY KEY,
    status      TEXT NOT NULL,      -- pending | applying | applied | skipped | failed | queued | submitting
    mode        TEXT NOT NULL,      -- auto | approval
    title       TEXT,
    job_json    TEXT,
    letter      TEXT,
    bid         DOUBLE PRECISION,
    slack_ts    TEXT,
    slack_channel TEXT,
    proposal_id TEXT,
    error       TEXT,
    created_at  TEXT NOT NULL,
    applied_at  TEXT,
    answers     TEXT,               -- JSON [{question, answer, needs}] for screening questions
    boost       INTEGER,            -- Connects you chose to boost with, on top of the cost of applying
    draft       TEXT                -- JSON {letter, answers} as the bot wrote it, to learn from your edits
)""",
    # Every job the search found, including the ones the filters turned down (and why).
    """CREATE TABLE IF NOT EXISTS jobs (
    job_id       TEXT PRIMARY KEY,
    title        TEXT,
    job_json     TEXT NOT NULL,
    published_at TEXT,
    found_at     TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    score        INTEGER,
    blockers     TEXT,               -- JSON [{code, text}], empty list = passes the filters
    matched      INTEGER NOT NULL DEFAULT 0,
    hidden       INTEGER NOT NULL DEFAULT 0,
    details      TEXT,               -- JSON from details.py (bids, interviews, questions)
    details_at   TEXT,
    boosts       TEXT                -- JSON from boosts.py: the top boosts other people placed
)""",
    "CREATE INDEX IF NOT EXISTS idx_jobs_published ON jobs (published_at)",
    # Our proposals as Upwork lists them, whoever sent them.
    """CREATE TABLE IF NOT EXISTS proposals (
    proposal_id TEXT PRIMARY KEY,
    job_id      TEXT,
    title       TEXT,
    status      TEXT,
    rate        DOUBLE PRECISION,
    boost       INTEGER,
    viewed      INTEGER,
    letter      TEXT,
    sent_at     TEXT,
    synced_at   TEXT NOT NULL,
    answers     TEXT                -- JSON [{question, answer}]
)""",
    "CREATE INDEX IF NOT EXISTS idx_proposals_job ON proposals (job_id)",
    """CREATE TABLE IF NOT EXISTS settings (
    name       TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
)""",
    # What the bot learned from your own letters (memory.py).
    """CREATE TABLE IF NOT EXISTS memory (
    note_id    TEXT PRIMARY KEY,
    kind       TEXT NOT NULL,       -- project | fact | style
    text       TEXT NOT NULL,
    state      TEXT NOT NULL,       -- on | check (waits for your OK) | off (you removed it)
    yours      INTEGER NOT NULL DEFAULT 0,  -- you wrote or confirmed it, so the bot won't change it
    source     TEXT,                -- JSON {job_id, title}
    why        TEXT,                -- what there is to check
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)""",
]


# Columns added after the first version, for databases that already exist.
_ADDED = [("applications", "answers", "TEXT"), ("applications", "boost", "INTEGER"), ("jobs", "boosts", "TEXT"),
          ("applications", "draft", "TEXT"), ("proposals", "answers", "TEXT")]


class _Postgres:
    """Just enough of the sqlite3 connection interface for the queries below."""

    def __init__(self, pool):
        self._pool, self._conn = pool, pool.getconn()

    def _cursor(self):
        return self._conn.cursor()

    def execute(self, sql, params=()):
        return self._cursor().execute(sql.replace("?", "%s"), tuple(params) or None)

    def executemany(self, sql, rows):
        cur = self._cursor()
        cur.executemany(sql.replace("?", "%s"), rows)
        return cur

    def commit(self):
        self._conn.commit()

    def close(self):
        self._conn.rollback()
        self._pool.putconn(self._conn)


_pool = None
_pool_lock = threading.Lock()


def is_persistent() -> bool:
    """True if the data survives a deploy."""
    return bool(config.DATABASE_URL)


def _postgres():
    global _pool
    with _pool_lock:
        if _pool is None:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool
            pool = ConnectionPool(config.DATABASE_URL, min_size=1, max_size=5, timeout=20, open=True,
                                  kwargs={"row_factory": dict_row, "client_encoding": "utf8"}, check=ConnectionPool.check_connection)
            conn = _Postgres(pool)
            try:
                for statement in _SCHEMA:
                    conn.execute(statement)
                for table, column, kind in _ADDED:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {kind}")
                conn.commit()
            finally:
                conn.close()
            _pool = pool
    return _Postgres(_pool)


def _connect():
    if is_persistent():
        return _postgres()
    conn = sqlite3.connect(config.DB_FILE, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    for statement in _SCHEMA:
        conn.execute(statement)
    for table, column, kind in _ADDED:
        if column not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
    conn.commit()
    return conn


def is_already_notified(job_id: str) -> bool:
    """Return True if this job_id has already been sent to the webhook."""
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT job_id FROM notified_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def mark_notified(job_ids: list[str]) -> None:
    """Insert one or more job IDs as notified (ignores duplicates)."""
    if not job_ids:
        return
    now = datetime.now(timezone.utc).isoformat()
    conn = _connect()
    try:
        conn.executemany(
            "INSERT INTO notified_jobs (job_id, notified_at) VALUES (?, ?) ON CONFLICT DO NOTHING",
            [(jid, now) for jid in job_ids],
        )
        conn.commit()
        logger.debug("Marked %d job(s) as notified.", len(job_ids))
    finally:
        conn.close()


def filter_unseen(job_ids: list[str]) -> set[str]:
    """Return the subset of job_ids that have NOT been notified yet."""
    if not job_ids:
        return set()
    conn = _connect()
    try:
        placeholders = ",".join("?" for _ in job_ids)
        rows = conn.execute(
            f"SELECT job_id FROM notified_jobs WHERE job_id IN ({placeholders})",
            job_ids,
        ).fetchall()
        seen = {r["job_id"] for r in rows}
        return set(job_ids) - seen
    finally:
        conn.close()


def prune_old_entries(days: int = 30) -> int:
    """Delete entries older than *days* days.  Returns count deleted."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    conn = _connect()
    try:
        cursor = conn.execute(
            "DELETE FROM notified_jobs WHERE notified_at < ?", (cutoff,)
        )
        conn.commit()
        deleted = cursor.rowcount
        if deleted:
            logger.info("Pruned %d old job entries (>%d days).", deleted, days)
        return deleted
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Applications (auto-apply + Slack approval queue)
# ---------------------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def add_application(job_id: str, mode: str, title: str, job: dict,
                    letter: str, bid: float, status: str = "pending") -> bool:
    """Insert a new application row. Returns False if the job already has one."""
    conn = _connect()
    try:
        cur = conn.execute(
            "INSERT INTO applications "
            "(job_id, status, mode, title, job_json, letter, bid, created_at) "
            "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
            (job_id, status, mode, title, json.dumps(job), letter, bid, _now()),
        )
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


def get_application(job_id: str) -> dict | None:
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM applications WHERE job_id = ?", (job_id,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


_UPDATABLE = {"status", "letter", "bid", "slack_ts", "slack_channel",
              "proposal_id", "error", "applied_at", "mode", "answers", "boost", "draft"}


def answers_of(app: dict) -> list[dict]:
    """Screening questions of a stored application: [{question, answer, needs}]."""
    return json.loads(app.get("answers") or "[]")


def as_draft(letter: str, answers: list[dict]) -> str:
    """What the bot wrote, kept next to your version of it."""
    return json.dumps({"letter": letter, "answers": answers})


def update_application(job_id: str, **fields) -> None:
    bad = set(fields) - _UPDATABLE
    if bad:
        raise ValueError(f"Cannot update fields: {bad}")
    if not fields:
        return
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn = _connect()
    try:
        conn.execute(
            f"UPDATE applications SET {sets} WHERE job_id = ?",
            [*fields.values(), job_id],
        )
        conn.commit()
    finally:
        conn.close()


def claim_for_apply(job_id: str) -> bool:
    """Atomically move pending -> applying so a double-click can't apply twice."""
    conn = _connect()
    try:
        cur = conn.execute(
            "UPDATE applications SET status = 'applying' "
            "WHERE job_id = ? AND status IN ('pending', 'failed')",
            (job_id,),
        )
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


def queue_for_mcp(job_id: str) -> bool:
    """pending/failed -> queued (waiting for the Claude session to submit)."""
    conn = _connect()
    try:
        cur = conn.execute(
            "UPDATE applications SET status = 'queued', error = NULL, applied_at = ? "
            "WHERE job_id = ? AND status IN ('pending', 'failed')",
            (_now(), job_id),
        )
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


def claim_queued(job_id: str) -> bool:
    """queued -> submitting, so a re-fired loop can't submit the same job twice."""
    conn = _connect()
    try:
        cur = conn.execute(
            "UPDATE applications SET status = 'submitting' WHERE job_id = ? AND status = 'queued'",
            (job_id,),
        )
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


def list_by_status(status: str) -> list[dict]:
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT * FROM applications WHERE status = ? ORDER BY created_at", (status,)
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def list_applications(status: str | None = None, limit: int = 50) -> list[dict]:
    conn = _connect()
    try:
        if status:
            rows = conn.execute(
                "SELECT job_id, status, mode, title, bid, error, proposal_id, created_at FROM applications "
                "WHERE status = ? ORDER BY created_at DESC LIMIT ?", (status, limit)).fetchall()
        else:
            rows = conn.execute(
                "SELECT job_id, status, mode, title, bid, error, proposal_id, created_at FROM applications "
                "ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def recent_applications(days: int = 14) -> list[dict]:
    """Non-skipped applications created in the last `days` days (with job_json)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT job_id, status, title, job_json FROM applications "
            "WHERE status != 'skipped' AND created_at >= ?", (cutoff,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def counts_since(iso_cutoff: str | None) -> dict:
    """Applications created since the cutoff, by current status."""
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM applications WHERE created_at >= ? GROUP BY status",
            (iso_cutoff or "",)).fetchall()
        return {r["status"]: int(r["n"]) for r in rows}
    finally:
        conn.close()


def counts_by_status() -> dict:
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM applications GROUP BY status"
        ).fetchall()
        return {r["status"]: int(r["n"]) for r in rows}
    finally:
        conn.close()


def applications_in_window(hours: int = 24) -> int:
    """Proposals submitted (or being submitted) in the rolling window."""
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM applications "
            "WHERE status IN ('applied', 'applying', 'queued', 'submitting') "
            "AND COALESCE(applied_at, created_at) >= ?",
            (cutoff,),
        ).fetchone()
        return int(row["n"])
    finally:
        conn.close()


def unclaim(job_id: str) -> None:
    """skipped/failed -> pending, so a job you change your mind about can be sent after all."""
    _run("UPDATE applications SET status = 'pending', error = NULL "
         "WHERE job_id = ? AND status IN ('skipped', 'failed')", (job_id,))


def save_draft(job: dict, letter: str, bid: float, answers: list[dict], note: str | None) -> None:
    """Store a letter written on request from the portal, replacing an earlier skipped draft."""
    _run("INSERT INTO applications (job_id, status, mode, title, job_json, letter, bid, answers, draft, error, created_at) "
         "VALUES (?, 'pending', 'approval', ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (job_id) DO UPDATE SET "
         "status = 'pending', mode = 'approval', job_json = excluded.job_json, letter = excluded.letter, "
         "bid = excluded.bid, answers = excluded.answers, draft = excluded.draft, error = excluded.error "
         "WHERE applications.status IN ('pending', 'skipped', 'failed')",
         (job["id"], job.get("title", ""), json.dumps(job), letter, bid, json.dumps(answers),
          as_draft(letter, answers), note, _now()))


# ---------------------------------------------------------------------------
# Small helpers for everything below
# ---------------------------------------------------------------------------

def _run(sql: str, params=()) -> int:
    conn = _connect()
    try:
        cur = conn.execute(sql, params)
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def _rows(sql: str, params=()) -> list[dict]:
    conn = _connect()
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Settings (filter changes made in the portal, Upwork login, Connects ...)
# ---------------------------------------------------------------------------

def get_setting(name: str, default=None):
    rows = _rows("SELECT value FROM settings WHERE name = ?", (name,))
    return json.loads(rows[0]["value"]) if rows else default


def set_setting(name: str, value) -> None:
    _run("INSERT INTO settings (name, value, updated_at) VALUES (?, ?, ?) "
         "ON CONFLICT (name) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
         (name, json.dumps(value), _now()))


# ---------------------------------------------------------------------------
# Jobs (the portal's list)
# ---------------------------------------------------------------------------

_UPSERT_JOB = (
    "INSERT INTO jobs (job_id, title, job_json, published_at, found_at, updated_at, score, blockers, matched) "
    "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT (job_id) DO UPDATE SET title = excluded.title, "
    "job_json = excluded.job_json, published_at = excluded.published_at, updated_at = excluded.updated_at, "
    "score = excluded.score, blockers = excluded.blockers, matched = excluded.matched")


def utc_iso(value: str | None) -> str | None:
    """Upwork's dates come in several shapes; stored dates must sort as text."""
    if not value:
        return None
    try:
        text = re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", str(value).replace("Z", "+00:00"))
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()


def save_jobs(jobs: list[dict]) -> None:
    """Add or refresh jobs. Each needs `fit_score` and `blockers` (see filters.evaluate)."""
    now = _now()
    rows = [(str(j["id"]), j.get("title", ""), json.dumps(j),
             utc_iso(j.get("publishedDateTime") or j.get("createdDateTime")) or now, now, now,
             j.get("fit_score"), json.dumps(j.get("blockers") or []), 0 if j.get("blockers") else 1)
            for j in jobs if j.get("id")]
    if not rows:
        return
    conn = _connect()
    try:
        conn.executemany(_UPSERT_JOB, rows)
        conn.commit()
    finally:
        conn.close()


def known_jobs(job_ids: list[str]) -> set[str]:
    if not job_ids:
        return set()
    marks = ",".join("?" for _ in job_ids)
    return {r["job_id"] for r in _rows(f"SELECT job_id FROM jobs WHERE job_id IN ({marks})", job_ids)}


_JOB_FROM = ("FROM jobs j LEFT JOIN applications a ON a.job_id = j.job_id "
             "LEFT JOIN (SELECT job_id, MAX(status) AS status FROM proposals GROUP BY job_id) p ON p.job_id = j.job_id ")
_SENT = "(p.job_id IS NOT NULL OR COALESCE(a.status, '') IN ('applied', 'applying', 'queued', 'submitting'))"
_OPEN = f"NOT {_SENT} AND j.hidden = 0 AND COALESCE(a.status, '') != 'skipped'"
JOB_VIEWS = {
    "review": f"{_OPEN} AND a.status IN ('pending', 'failed')",
    "matches": f"{_OPEN} AND a.status IS NULL AND j.matched = 1",
    "filtered": f"{_OPEN} AND a.status IS NULL AND j.matched = 0",
    "skipped": f"NOT {_SENT} AND (j.hidden = 1 OR a.status = 'skipped')",
    "sent": _SENT,
    "all": "1 = 1",
}
JOB_SORTS = {"newest": "j.published_at DESC", "fit": "j.score DESC, j.published_at DESC"}


def list_jobs(view: str = "all", search: str = "", blocker: str = "", sort: str = "newest",
              limit: int = 50, offset: int = 0) -> tuple[list[dict], int]:
    """(page of jobs with their application status, total)."""
    where, params = [JOB_VIEWS[view]], []
    if search:
        where.append("LOWER(j.job_json) LIKE ?")
        params.append(f"%{search.lower()}%")
    if blocker:
        where.append("j.blockers LIKE ?")
        params.append(f'%"{blocker}"%')
    clause = _JOB_FROM + "WHERE " + " AND ".join(where)
    total = _rows(f"SELECT COUNT(*) AS n {clause}", params)[0]["n"]
    rows = _rows(f"SELECT j.*, a.status AS app_status, a.error AS app_error, p.status AS proposal_status "
                 f"{clause} ORDER BY {JOB_SORTS[sort]} LIMIT ? OFFSET ?", [*params, limit, offset])
    return rows, int(total)


def job_counts() -> dict:
    columns = ", ".join(f"SUM(CASE WHEN {sql} THEN 1 ELSE 0 END) AS n_{name}" for name, sql in JOB_VIEWS.items())
    return {k[2:]: int(v or 0) for k, v in _rows(f"SELECT {columns} {_JOB_FROM}")[0].items()}


def get_job(job_id: str) -> dict | None:
    rows = _rows(f"SELECT j.*, a.status AS app_status, p.status AS proposal_status {_JOB_FROM} WHERE j.job_id = ?",
                 (job_id,))
    return rows[0] if rows else None


def recent_jobs(days: int = 7) -> list[dict]:
    """The stored Upwork data of recent jobs (to try out filter changes)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    return [json.loads(r["job_json"]) for r in
            _rows("SELECT job_json FROM jobs WHERE published_at >= ?", (cutoff,))]


def jobs_to_draft(limit: int) -> list[dict]:
    """Newest matches nobody has looked at yet."""
    rows = _rows(f"SELECT j.job_json {_JOB_FROM} WHERE {JOB_VIEWS['matches']} "
                 "AND j.job_id NOT IN (SELECT job_id FROM notified_jobs) ORDER BY j.published_at DESC, j.job_id LIMIT ?", (limit,))
    return [json.loads(r["job_json"]) for r in rows]


def drafts_since(hours: int) -> int:
    """Letters written for jobs in the rolling window."""
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    return int(_rows("SELECT COUNT(*) AS n FROM applications WHERE created_at >= ? AND COALESCE(letter, '') != ''",
                     (cutoff,))[0]["n"])


def hide_job(job_id: str, hidden: bool) -> None:
    _run("UPDATE jobs SET hidden = ? WHERE job_id = ?", (int(hidden), job_id))


def save_details(job_id: str, details: dict) -> None:
    _run("UPDATE jobs SET details = ?, details_at = ? WHERE job_id = ?", (json.dumps(details), _now(), job_id))


def save_boosts(job_id: str, boosts: dict) -> None:
    _run("UPDATE jobs SET boosts = ? WHERE job_id = ?", (json.dumps(boosts), job_id))


def prune_jobs(days: int = 30) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    return _run("DELETE FROM jobs WHERE updated_at < ? AND job_id NOT IN (SELECT job_id FROM applications)", (cutoff,))


# ---------------------------------------------------------------------------
# Proposals as Upwork lists them
# ---------------------------------------------------------------------------

def save_proposals(rows: list[dict]) -> None:
    if not rows:
        return
    now = _now()
    conn = _connect()
    try:
        conn.executemany(
            "INSERT INTO proposals (proposal_id, job_id, title, status, rate, boost, viewed, letter, sent_at, synced_at, "
            "answers) VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT (proposal_id) DO UPDATE SET status = excluded.status, "
            "title = excluded.title, rate = excluded.rate, boost = excluded.boost, viewed = excluded.viewed, "
            "letter = COALESCE(excluded.letter, proposals.letter), "
            "answers = COALESCE(excluded.answers, proposals.answers), synced_at = excluded.synced_at",
            [(p["proposal_id"], p["job_id"], p["title"], p["status"], p.get("rate"), p.get("boost"),
              None if p.get("viewed") is None else int(p["viewed"]), p.get("letter"), p.get("sent_at"), now,
              None if p.get("answers") is None else json.dumps(p["answers"]))
             for p in rows])
        conn.commit()
    finally:
        conn.close()


def list_proposals(limit: int = 2000) -> list[dict]:
    return _rows("SELECT * FROM proposals ORDER BY sent_at DESC LIMIT ?", (limit,))


def proposals_for(job_id: str) -> list[dict]:
    return _rows("SELECT * FROM proposals WHERE job_id = ? ORDER BY sent_at DESC", (job_id,))


def proposals_since(hours: int) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    return int(_rows("SELECT COUNT(*) AS n FROM proposals WHERE sent_at >= ?", (cutoff,))[0]["n"])


# ---------------------------------------------------------------------------
# Memory (what the bot learned from your own letters)
# ---------------------------------------------------------------------------

def sent_letters(limit: int) -> list[dict]:
    """The latest letters that went out, as Upwork or the bot has them, next to the bot's own draft if
    it wrote one. Upwork's copy wins: it also has what you changed there."""
    rows = _rows(
        "SELECT p.job_id, p.title, p.sent_at, p.letter, a.letter AS bot_letter, a.draft, COALESCE(p.answers, a.answers) AS answers FROM proposals p "
        "LEFT JOIN applications a ON a.job_id = p.job_id WHERE COALESCE(p.letter, '') != '' "
        "ORDER BY p.sent_at DESC LIMIT ?", (limit,))
    listed = {r["job_id"] for r in rows}
    rows += [r for r in _rows(
        "SELECT job_id, title, applied_at AS sent_at, letter, letter AS bot_letter, draft, answers FROM applications "
        "WHERE status = 'applied' AND COALESCE(letter, '') != '' ORDER BY applied_at DESC LIMIT ?", (limit,))
        if r["job_id"] not in listed]
    return sorted(rows, key=lambda r: r["sent_at"] or "", reverse=True)[:limit]


def notes(state: str | None = None) -> list[dict]:
    rows = _rows("SELECT * FROM memory ORDER BY updated_at DESC, note_id")
    return [{**r, "source": json.loads(r["source"] or "{}")} for r in rows if state in (None, r["state"])]


def add_note(kind: str, text: str, state: str = "on", source: dict | None = None, why: str | None = None) -> str:
    note_id = uuid.uuid4().hex[:8]
    _run("INSERT INTO memory (note_id, kind, text, state, yours, source, why, created_at, updated_at) "
         "VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?)",
         (note_id, kind, text, state, json.dumps(source or {}), why, _now(), _now()))
    return note_id


def update_note(note_id: str, **fields) -> None:
    if set(fields) - {"text", "state", "yours", "source", "why"}:
        raise ValueError(f"Cannot update fields: {set(fields)}")
    if "source" in fields:
        fields["source"] = json.dumps(fields["source"])
    sets = "".join(f"{k} = ?, " for k in fields)
    _run(f"UPDATE memory SET {sets}updated_at = ? WHERE note_id = ?", (*fields.values(), _now(), note_id))


def delete_note(note_id: str) -> None:
    _run("DELETE FROM memory WHERE note_id = ?", (note_id,))
