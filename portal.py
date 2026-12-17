"""
portal.py — The web portal: find, read, approve and manage jobs, proposals and rules.

Nothing is ever sent to Upwork by opening a page. Only "Approve and send" does that, and it
goes through pipeline.apply_application like the Slack link, with the same daily cap and
double-send protection.
"""

import collections
import json
import logging
import threading
from datetime import datetime, timezone

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, url_for

import access
import account
import boosts
import config
import countries
import cover_letter
import db
import details
import events
import filters as job_filters
import heartbeat
import memory
import pipeline
import review
import scheduler
import scoring
import settings
import upwork_client

logger = logging.getLogger(__name__)

portal = Blueprint("portal", __name__)

PAGE_SIZE = 40
VIEW_NAMES = {"review": "Ready to review", "matches": "Matches", "filtered": "Filtered out",
              "skipped": "Skipped", "sent": "Applied", "all": "All"}

_drafting: set[str] = set()                 # jobs a letter is being written for
_draft_errors: dict[str, str] = {}
_draft_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

@portal.app_template_filter("ago")
def ago(iso: str | None) -> str:
    when = db.utc_iso(iso)
    if not when:
        return "unknown"
    seconds = (datetime.now(timezone.utc) - datetime.fromisoformat(when)).total_seconds()
    if seconds < 60:
        return "just now"
    for size, name in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            n = int(seconds // size)
            return f"{n} {name}{'s' if n > 1 else ''} ago"


@portal.app_template_filter("dollars")
def dollars(value) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "unknown"
    return f"${number:,.0f}" if number >= 1000 or number == int(number) else f"${number:,.2f}"


def _pay(job: dict) -> str:
    fixed = scoring.fixed_budget(job)
    if fixed is not None:
        return f"{dollars(fixed)} fixed"
    low, high = scoring.hourly_range(job)
    if low is None and high is None:
        return "Hourly, no rate given"
    text = f"{dollars(low)} to {dollars(high)}/hr" if low and high else f"{dollars(high or low)}/hr"
    return text + (" (Upwork's default)" if job.get("hourlyBudgetType") == "DEFAULT" else "")


def _view(row: dict) -> dict:
    """A job row ready for the templates."""
    job = json.loads(row["job_json"])
    client = job.get("client") or {}
    posted, hires = client.get("totalPostedJobs") or 0, client.get("totalHires") or 0
    spent = (client.get("totalSpent") or {}).get("rawValue")
    return {
        **row, "job": job, "pay": _pay(job), "blockers": json.loads(row.get("blockers") or "[]"),
        "country": countries.normalize((client.get("location") or {}).get("country")) or "Country unknown",
        "skills": [s.get("prettyName") or s.get("name") for s in job.get("skills") or []],
        "client": {
            "spent": spent, "reviews": client.get("totalReviews") or 0, "rating": client.get("totalFeedback") or 0,
            "posted": posted, "hires": hires, "hire_rate": min(100, round(100 * hires / posted)) if posted else None,
            "new": not float(spent or 0) and not client.get("totalReviews"),
            "known": not job.get("added_by_hand"),
        },
        "applicants": job.get("totalApplicants"),
        "details": json.loads(row["details"]) if row.get("details") else None,
    }


@portal.app_context_processor
def _common() -> dict:
    return {"persistent": db.is_persistent(), "status_labels": account.STATUS_LABELS,
            "blocker_names": job_filters.BLOCKER_NAMES, "login_problem": upwork_client.login_problem()}


# ---------------------------------------------------------------------------
# Overview
# ---------------------------------------------------------------------------

@portal.get("/")
@access.required
def overview():
    filters = config.load_filters()
    counts = db.job_counts()
    waiting, _ = db.list_jobs("review", limit=8)
    matches, _ = db.list_jobs("matches", limit=8)
    return render_template(
        "overview.html", page="overview", counts=counts, waiting=[_view(r) for r in waiting],
        matches=[_view(r) for r in matches], connects=db.get_setting("connects") or {},
        sent_day=db.proposals_since(24), sent_week=db.proposals_since(24 * 7),
        cap_used=db.applications_in_window(24), cap=int(filters["apply"].get("daily_cap", 10)),
        poll=heartbeat.snapshot(), running=scheduler.is_running(), minutes=config.POLL_INTERVAL_MINUTES,
        auto_on=pipeline.auto_apply_on(filters))


@portal.post("/check-now")
@access.required
def check_now():
    if scheduler.is_running():
        scheduler.check_now()
        flash("Checking Upwork now. New jobs show up here in about a minute.")
    else:
        flash("The bot isn't connected to Upwork. Sign in with Upwork first.", "error")
    return redirect(url_for("portal.overview"))


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------

@portal.get("/jobs")
@access.required
def jobs():
    view = request.args.get("view", "review")
    sort = request.args.get("sort", "newest")
    blocker = request.args.get("reason", "")
    if view not in VIEW_NAMES or sort not in db.JOB_SORTS or (blocker and blocker not in job_filters.BLOCKER_NAMES):
        abort(404)
    search = request.args.get("q", "").strip()[:100]
    page = max(1, request.args.get("page", 1, type=int))
    rows, total = db.list_jobs(view, search, blocker, sort, PAGE_SIZE, (page - 1) * PAGE_SIZE)
    return render_template(
        "jobs.html", page="jobs", rows=[_view(r) for r in rows], total=total, view=view, views=VIEW_NAMES,
        counts=db.job_counts(), q=search, sort=sort, reason=blocker, number=page,
        last=max(1, -(-total // PAGE_SIZE)))


def _job_or_404(job_id: str) -> dict:
    row = db.get_job(job_id)
    if not row:
        abort(404)
    return row


def _to_job(job_id: str):
    return redirect(url_for("portal.job", job_id=job_id))


@portal.get("/jobs/<job_id>")
@access.required
def job(job_id):
    row = _job_or_404(job_id)
    detail_error = None
    if not row.get("details") and scheduler.is_running():
        detail_error = details.refresh(job_id)
        row = _job_or_404(job_id)
    app = db.get_application(job_id)
    balance = (db.get_setting("connects") or {}).get("balance")
    note = ((app or {}).get("error") or "").split(cover_letter.NEEDS_NOTE)[0].strip()
    return render_template(
        "job.html", page="jobs", row=_view(row), app=app, note=note, detail_error=detail_error,
        editable=bool(app) and app["status"] in review.EDITABLE, answers=db.answers_of(app) if app else [],
        missing=pipeline.missing_input(app) if app else [], proposals=db.proposals_for(job_id),
        drafting=job_id in _drafting, draft_error=_draft_errors.get(job_id), max_letter=pipeline.MAX_LETTER,
        boosts=json.loads(row["boosts"]) if row.get("boosts") else None, slots=boosts.SLOTS, balance=balance,
        my_boost=boosts.by_job((db.get_setting("connects") or {}).get("history")).get(job_id))


@portal.post("/jobs/<job_id>/boosts")
@access.required
def job_boosts(job_id):
    """The top boosts on a job right now. Separate from the page, so typed text isn't lost."""
    _job_or_404(job_id)
    found = boosts.refresh(job_id)
    return jsonify(**found, ago=ago(found["checked_at"]) if found["checked_at"] else None)


@portal.post("/jobs/add")
@access.required
def add_job():
    """Paste a job link from an alert email or Upwork itself."""
    job_id = details.job_id_from(request.form.get("link", ""))
    if not job_id:
        flash("That doesn't look like an Upwork job link.", "error")
        return redirect(url_for("portal.jobs"))
    row = db.get_job(job_id)
    if not row:
        try:
            posting = details.fetch(job_id)
        except Exception as exc:
            flash(f"Couldn't load that job: {exc}", "error")
            return redirect(url_for("portal.jobs"))
        found = job_filters.evaluate(details.as_search_job(posting), config.load_filters())
        db.save_jobs([found])
        db.save_details(job_id, details.summary(posting))
        db.mark_notified([job_id])      # you decide about this one, the bot leaves it alone
        row = db.get_job(job_id)
    if not row["proposal_status"] and not db.get_application(job_id):
        _start_letter(job_id, row)      # a pasted job is one you want a letter for
    return _to_job(job_id)


@portal.post("/jobs/<job_id>/refresh")
@access.required
def refresh_job(job_id):
    _job_or_404(job_id)
    error = details.refresh(job_id)
    flash(f"Couldn't refresh: {error}" if error else "Updated from Upwork.", "error" if error else "message")
    return _to_job(job_id)


def _write_letter(job_id: str, job: dict) -> None:
    try:
        pipeline.draft_on_request(job, config.load_filters())
        _draft_errors.pop(job_id, None)
    except Exception as exc:
        logger.exception("Writing a letter for %s failed", job_id)
        _draft_errors[job_id] = str(exc)[:300]
    finally:
        with _draft_lock:
            _drafting.discard(job_id)


def _start_letter(job_id: str, row: dict) -> None:
    with _draft_lock:
        start = job_id not in _drafting
        _drafting.add(job_id)
    if start:
        db.hide_job(job_id, False)
        threading.Thread(target=_write_letter, args=(job_id, json.loads(row["job_json"])), daemon=True).start()


@portal.post("/jobs/<job_id>/draft")
@access.required
def draft(job_id):
    row = _job_or_404(job_id)
    app = db.get_application(job_id)
    if row["proposal_status"] or (app and app["status"] not in ("pending", "failed", "skipped")):
        flash("You already applied to this job.", "error")
        return _to_job(job_id)
    _start_letter(job_id, row)
    return _to_job(job_id)


@portal.get("/jobs/<job_id>/drafting")
@access.required
def drafting(job_id):
    return jsonify(drafting=job_id in _drafting)


@portal.post("/jobs/<job_id>/letter")
@access.required
def letter(job_id):
    """Save or send the letter."""
    app = db.get_application(job_id)
    if not app:
        abort(404)
    if app["status"] not in review.EDITABLE:
        flash(f"Nothing changed: this job is already {app['status']}.", "error")
        return _to_job(job_id)
    error = review._save(app)
    if error:
        flash(error, "error")
    elif request.form.get("action") == "apply":
        db.update_application(job_id, mode="approval")
        result = pipeline.apply_application(job_id, config.load_filters())
        flash(result["message"], "message" if result["ok"] else "error")
    else:
        flash("Saved. Nothing has been sent yet.")
    return _to_job(job_id)


@portal.post("/jobs/<job_id>/skip")
@access.required
def skip(job_id):
    _job_or_404(job_id)
    if db.get_application(job_id):
        result = pipeline.skip_application(job_id, config.load_filters(), notify=False)
        if not result["ok"]:
            flash(result["message"], "error")
            return _to_job(job_id)
    db.hide_job(job_id, True)
    flash("Skipped. You can bring it back from the Skipped list.")
    return redirect(url_for("portal.jobs", view=request.form.get("back") if request.form.get("back") in VIEW_NAMES
                            else "review"))


@portal.post("/jobs/<job_id>/restore")
@access.required
def restore(job_id):
    _job_or_404(job_id)
    db.hide_job(job_id, False)
    app = db.get_application(job_id)
    if app and app["letter"]:
        db.unclaim(job_id)
    flash("Back on your list.")
    return _to_job(job_id)


# ---------------------------------------------------------------------------
# Applied, Connects
# ---------------------------------------------------------------------------

@portal.get("/applied")
@access.required
def applied():
    rows = db.list_proposals()
    status = request.args.get("status", "")
    labels = [account.STATUS_LABELS.get(r["status"], r["status"]) for r in rows]
    known = db.known_jobs([r["job_id"] for r in rows])
    history = (db.get_setting("connects") or {}).get("history")
    placed = boosts.by_job(history)
    shown = [{**r, "label": label, "known": r["job_id"] in known, "boosted_with": placed.get(r["job_id"], {}).get("bid")}
             for r, label in zip(rows, labels) if not status or label == status]
    return render_template("applied.html", page="applied", rows=shown, total=len(rows), status=status,
                           statuses=collections.Counter(labels), viewed=sum(bool(r["viewed"]) for r in rows),
                           sync=db.get_setting("proposals_sync") or {}, boosting=boosts.results(rows, history),
                           queue=[a for a in db.list_applications(limit=200)
                                  if a["status"] in ("queued", "submitting", "applying", "failed")])


@portal.get("/connects")
@access.required
def connects():
    data = db.get_setting("connects") or {}
    spent = sum(abs(h["amount"] or 0) for h in data.get("history") or [] if h["type"] == "DEBIT")
    return render_template("connects.html", page="connects", data=data, spent=f"{spent:g}")


@portal.post("/sync")
@access.required
def sync():
    """Copy proposals and Connects again."""
    target = "portal.connects" if request.form.get("what") == "connects" else "portal.applied"
    error = account.sync_connects() if target == "portal.connects" else account.sync_proposals()
    if not error:       # the page itself shows why an update failed
        flash("Updated from Upwork.")
    return redirect(url_for(target))


# ---------------------------------------------------------------------------
# Memory
# ---------------------------------------------------------------------------

@portal.get("/memory")
@access.required
def memory_view():
    notes = [{**n, "known": bool(n["source"].get("job_id")) and bool(db.known_jobs([n["source"]["job_id"]]))}
             for n in db.notes()]
    return render_template("memory.html", page="memory", kinds=memory.KINDS, notes=notes, info=memory.status(),
                           learning=memory.is_learning(), hours=memory.EVERY_HOURS, max_note=memory.MAX_NOTE,
                           max_told=memory.MAX_TOLD, waiting=len(db.get_setting("memory_inbox") or []))


@portal.post("/memory/teach")
@access.required
def memory_teach():
    text = request.form.get("text", "").replace("\r\n", "\n").strip()
    if not text:
        flash("Type or paste something first.", "error")
    elif len(text) > memory.MAX_TOLD:
        flash(f"That's {len(text):,} characters. Send it in parts of at most {memory.MAX_TOLD:,}.", "error")
    else:
        memory.teach(text)
        memory.learn_in_background()
        flash("Got it. The notes show up here in about a minute.")
    return redirect(url_for("portal.memory_view"))


@portal.post("/memory/learn")
@access.required
def memory_learn():
    memory.learn_in_background()
    flash("Going through your recent letters now. This can take a few minutes.")
    return redirect(url_for("portal.memory_view"))


@portal.get("/memory/learning")
@access.required
def memory_learning():
    return jsonify(learning=memory.is_learning())


@portal.post("/memory/<note_id>")
@access.required
def memory_note(note_id):
    note = next((n for n in db.notes() if n["note_id"] == note_id), None)
    if not note:
        flash("That note has changed in the meantime.", "error")
        return redirect(url_for("portal.memory_view"))
    action, text = request.form.get("action"), " ".join(request.form.get("text", note["text"]).split())
    if action == "remove":
        db.update_note(note_id, state="off", yours=1)
        flash("Removed. The bot won't use it or learn it again.")
    elif action in ("save", "use"):
        if not text or len(text) > memory.MAX_NOTE:
            flash(f"A note needs 1 to {memory.MAX_NOTE} characters.", "error")
        else:
            db.update_note(note_id, text=text, state="on", yours=1, why=None)
            flash("Saved. New letters use it from now on.")
    else:
        abort(400)
    return redirect(url_for("portal.memory_view"))


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------

def _try_out(filters: dict) -> dict:
    """How many of this week's jobs pass, and what stops the others."""
    reasons, passed, jobs_seen = collections.Counter(), 0, db.recent_jobs(7)
    for item in jobs_seen:
        blockers = job_filters.evaluate(item, filters)["blockers"]
        passed += not blockers
        reasons.update(b["code"] for b in blockers)
    return {"total": len(jobs_seen), "passed": passed,
            "reasons": [{"code": c, "name": job_filters.BLOCKER_NAMES[c], "count": n}
                        for c, n in reasons.most_common()]}


@portal.get("/rules")
@access.required
def rules():
    filters = config.load_filters()
    return render_template("rules.html", page="rules", groups=settings.FILTERS, auto=settings.AUTO, filters=filters,
                           result=_try_out(filters), auto_on=pipeline.auto_apply_on(filters),
                           changed=bool(settings.saved()))


@portal.post("/rules/try")
@access.required
def rules_try():
    """Live preview while you edit."""
    changes, problems = settings.read(settings.filter_fields(), request.form)
    if problems:
        return jsonify(problems=problems)
    # Only what is already stored can be judged: new search words show up after the next check.
    return jsonify(_try_out(config.load_filters(config._merge(settings.saved(), changes))))


def _re_evaluate() -> int:
    """Apply changed rules to the stored jobs. Returns how many pass now."""
    filters = config.load_filters()
    items = [job_filters.evaluate(j, filters) for j in db.recent_jobs(30)]
    db.save_jobs(items)
    return sum(not j["blockers"] for j in items)


@portal.post("/rules")
@access.required
def save_rules():
    fields = settings.filter_fields()
    if request.form.get("action") == "reset":
        settings.reset(fields)
        flash(f"Back to the original filters. {_re_evaluate()} stored jobs match.")
        return redirect(url_for("portal.rules"))
    changes, problems = settings.read(fields, request.form)
    if problems:
        flash("Not saved. " + " ".join(problems), "error")
        return redirect(url_for("portal.rules"))
    settings.save(changes)
    flash(f"Saved. {_re_evaluate()} stored jobs match now.")
    return redirect(url_for("portal.rules"))


@portal.post("/rules/auto")
@access.required
def save_auto():
    changes, problems = settings.read(settings.AUTO, request.form)
    turn_on = request.form.get("enabled") == "on"
    if turn_on and not db.is_persistent():
        # A wiped database would forget what was sent and how many went out today.
        problems.append("Auto-apply needs a permanent database first.")
    if problems:
        flash("Not saved. " + " ".join(problems), "error")
        return redirect(url_for("portal.rules") + "#auto")
    changes["apply"].setdefault("auto", {})["enabled"] = turn_on
    settings.save(changes)
    flash("Auto-apply is on. Matching jobs go out without asking you." if turn_on
          else "Saved. Auto-apply is off, so every proposal waits for you.")
    return redirect(url_for("portal.rules") + "#auto")
