"""
scheduler.py — APScheduler-based poll loop.

Runs the search → filter → dedup → notify pipeline on a fixed interval.
"""

import logging
import threading
import time

from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED
from apscheduler.schedulers.background import BackgroundScheduler

import account
import applied_jobs
import config
import db
import filters
import heartbeat
import memory
import notifier
import pipeline
import profile_metrics

logger = logging.getLogger(__name__)


def _run_poll() -> tuple[int, int, int]:
    """One search → store → draft pass. Returns (matched, new, handled); raises on failure."""
    # 1. Search (raises SearchError if even the first page fails) and keep everything found,
    #    so the portal can show what was turned down too.
    found = filters.search_all()
    matched = sum(not j["blockers"] for j in found)
    db.save_jobs(found)

    # 2. Pick the newest matches nobody has looked at yet, also ones left over from earlier polls
    app_filters = config.load_filters()
    cfg = app_filters.get("apply") or {}
    room = int(cfg.get("max_drafts_per_day", 25)) - db.drafts_since(24)
    waiting = db.jobs_to_draft(500)
    for job in waiting:
        filters.evaluate(job, app_filters)      # a job stored days ago may be too old by now
    new_jobs = [j for j in waiting if not j["blockers"]]
    batch = new_jobs[:max(0, min(room, int(cfg.get("max_per_cycle", 20))))]
    logger.info("%d match(es) waiting for a letter, writing %d now.", len(new_jobs), len(batch))

    handled: set[str] = set()
    if batch:
        # Best effort; failures only log a warning. Ask Upwork about exactly these jobs,
        # and load our latest proposal titles to flag reposts.
        applied_jobs.check_jobs([j["id"] for j in batch])
        applied_jobs.refresh_recent()

        # 3. Draft letters, auto-apply / queue for approval, alert Slack (via n8n)
        handled = pipeline.process_jobs(batch, app_filters)
        if config.WEBHOOK_URL:      # optional legacy webhook
            notifier.notify_jobs(batch)

        # 4. Mark as seen only what the pipeline handled; transient failures
        #    (e.g. the letter API was down) are retried next cycle.
        db.mark_notified([jid for jid in handled if jid])

    # 5. Prune old entries
    db.prune_old_entries(days=30)
    db.prune_jobs(days=30)

    logger.info("✅ Poll cycle complete. Handled %d job(s).", len(handled))
    return matched, len(batch), len(handled)


_poll_lock = threading.Lock()


def poll_cycle() -> None:
    """Single poll iteration, wrapped so every run is recorded for the heartbeat."""
    if not _poll_lock.acquire(blocking=False):
        return      # "Check now" in the portal while a scheduled poll is running
    try:
        _poll()
    finally:
        _poll_lock.release()


def _poll() -> None:
    logger.info("⏳ Starting poll cycle …")
    started = time.time()
    matched = new = handled = 0
    error = None
    try:
        matched, new, handled = _run_poll()
    except Exception as exc:
        logger.exception("Poll cycle failed.")
        error = f"{type(exc).__name__}: {exc}"
    app_filters = config.load_filters()
    heartbeat.record_poll(matched, new, handled, time.time() - started, error)
    if error:
        heartbeat.alert_error(error, app_filters)
    heartbeat.maybe_beat(app_filters)


def metrics_cycle() -> None:
    """Fetch today's profile stats snapshot and persist it to JSON."""
    logger.info("⏳ Fetching profile metrics …")
    try:
        snapshot = profile_metrics.fetch_profile_metrics()
        profile_metrics.save_metrics(snapshot)
        logger.info("✅ Profile metrics saved for %s.", snapshot["date"])
    except Exception:
        logger.exception("Profile metrics fetch failed — will retry next run.")


def account_cycle() -> None:
    """Copy our proposals and Connects from Upwork for the portal, and learn from new letters. Best effort."""
    account.sync_proposals()
    account.sync_connects()
    memory.learn_if_due()


def _job_listener(event):
    if event.exception:
        logger.error("Scheduled job crashed: %s", event.exception)
    else:
        logger.debug("Scheduled job finished successfully.")


_scheduler: BackgroundScheduler | None = None


def is_running() -> bool:
    return _scheduler is not None


def check_now() -> None:
    """Run a poll in the background right away (portal button)."""
    if _scheduler:
        _scheduler.add_job(poll_cycle, trigger="date", id="upwork_poll_manual", replace_existing=True)


def start_scheduler() -> BackgroundScheduler:
    """Configure and start the background scheduler. Returns the instance."""
    global _scheduler
    if _scheduler:
        return _scheduler
    interval = config.POLL_INTERVAL_MINUTES
    logger.info("🚀 Starting scheduler — polling every %d minute(s).", interval)

    scheduler = BackgroundScheduler()

    scheduler.add_listener(_job_listener, EVENT_JOB_EXECUTED | EVENT_JOB_ERROR)

    scheduler.add_job(
        poll_cycle,
        trigger="interval",
        minutes=interval,
        id="upwork_poll",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=300,
    )

    # Run one poll cycle immediately on start-up
    scheduler.add_job(
        poll_cycle,
        trigger="date",          # run once, right now
        id="upwork_poll_initial",
        replace_existing=True,
    )

    # Our own proposals and Connects balance, for the portal: now, then every 30 minutes
    scheduler.add_job(account_cycle, trigger="date", id="account_initial", replace_existing=True)
    scheduler.add_job(account_cycle, trigger="interval", minutes=30, id="account", replace_existing=True,
                      coalesce=True, max_instances=1, misfire_grace_time=600)

    # Daily cron: fetch profile metrics at midnight UTC
    scheduler.add_job(
        metrics_cycle,
        trigger="cron",
        hour=0,
        minute=0,
        id="profile_metrics_daily",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )

    # Also run one metrics fetch immediately on start-up
    scheduler.add_job(
        metrics_cycle,
        trigger="date",
        id="profile_metrics_initial",
        replace_existing=True,
    )

    # Tell Slack the bot is up and logged in (runs in the background; never blocks start-up).
    scheduler.add_job(
        lambda: heartbeat.send_started(config.load_filters()),
        trigger="date",
        id="heartbeat_started",
        replace_existing=True,
    )

    scheduler.start()
    _scheduler = scheduler
    logger.info("Scheduler started in background.")
    return scheduler
