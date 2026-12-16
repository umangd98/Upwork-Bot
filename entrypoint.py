#!/usr/bin/env python3
"""
entrypoint.py — Main entry point for the Upwork Job Scraper Bot.

The portal always runs. The polling scheduler starts with it, or right after the first
login if the bot isn't connected to Upwork yet.
"""

import argparse
import logging
import sys

import config
from upwork_client import has_valid_token

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("upwork_bot")


def main() -> None:
    parser = argparse.ArgumentParser(description="Upwork Job Scraper Bot")
    parser.add_argument(
        "--cli",
        action="store_true",
        help="Connect to Upwork from the terminal instead of the browser.",
    )
    parser.add_argument(
        "--auth-only",
        action="store_true",
        help="Run only the auth flow, then exit (don't start the scheduler).",
    )
    args = parser.parse_args()

    # ── Validate essential config ──
    if not config.UPWORK_CLIENT_ID or not config.UPWORK_CLIENT_SECRET:
        logger.error(
            "UPWORK_CLIENT_ID and UPWORK_CLIENT_SECRET must be set. "
            "Copy .env.example → .env and fill in your credentials."
        )
        sys.exit(1)

    # ── Step 1: Connect from the terminal, if asked to ──
    if args.cli and not has_valid_token():
        from auth_server import run_cli_auth
        run_cli_auth()
    if args.auth_only:
        logger.info("--auth-only: %s", "tokens are saved." if has_valid_token() else "use it together with --cli.")
        return

    # ── Step 2: Validate webhook ──
    if not config.WEBHOOK_URL:
        logger.warning(
            "WEBHOOK_URL is not set. Notifications will be skipped. "
            "Set it in .env to enable webhook delivery."
        )

    import applier
    gaps = applier.missing_settings()
    if gaps:
        logger.warning("Applying will fail until these are set: %s", ", ".join(gaps))

    import looms
    logger.info("Looms ready for proposals: %d.", len(looms.available(config.load_filters())))

    # ── Step 3: Start the scheduler (background) and the portal (main thread) ──
    from dashboard import run_dashboard
    if has_valid_token():
        from scheduler import start_scheduler
        start_scheduler()   # non-blocking; runs in daemon threads
    else:
        logger.info("Not connected to Upwork yet. Open /login; the scheduler starts right after.")
    run_dashboard()         # blocks the main thread


if __name__ == "__main__":
    main()
