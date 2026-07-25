#!/usr/bin/env python3
"""Daily digest entry point — run by brand-watch-digest.timer at 8:00am Central.

Collects the last 24h of leads scoring at or above digest_threshold (including
ones already pushed as instant alerts, labelled as such), formats them with one
Claude call, sends one ntfy push, appends to the digest log, and marks the
included leads as digested.

If there are zero qualifying leads it sends nothing. No empty digests.
"""

from __future__ import annotations

import argparse
import sys
from typing import Any

from watch import db, digest, score
from watch.config import ConfigError, get, load_config, resolve_path, setup_logging


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="digest_main.py", description="Send the daily Brand Watch digest."
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    parser.add_argument("-c", "--config", default=None, help="path to config.yaml")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the digest instead of sending it; marks nothing as digested",
    )
    parser.add_argument(
        "--hours", type=int, default=24, help="lookback window (default 24)"
    )
    parser.add_argument(
        "--no-claude",
        action="store_true",
        help="use the local formatter instead of a Claude call",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    log = setup_logging(args.verbose)

    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        log.error("%s", exc)
        return 1

    conn = db.connect(
        resolve_path(cfg, str(get(cfg, "database.path", "data/leads.db")))
    )
    threshold = int(get(cfg, "thresholds.digest_threshold", 50))
    leads = db.leads_for_digest(conn, hours=args.hours, min_score=threshold)

    if not leads:
        log.info(
            "no leads in the last %dh at or above %d — sending nothing",
            args.hours,
            threshold,
        )
        return 0

    client = None
    if not args.no_claude:
        try:
            client = score.build_client()
        except Exception as exc:
            log.warning("no Anthropic client (%s); using local formatter", exc)

    body = digest.build_digest(client, cfg, leads)
    if not body.strip():
        log.error("digest body came back empty; not sending")
        return 1

    title = digest.digest_title(cfg, len(leads))

    if args.dry_run:
        print(f"{title}\n")
        print(body)
        log.info("--dry-run: nothing sent, nothing marked as digested")
        return 0

    sent = digest.send_digest(cfg, title, body)
    digest.append_log(cfg, title, body)

    if not sent:
        # Leave statuses alone so the next run can try again rather than
        # silently swallowing a day of leads.
        log.error("digest push failed; leads left un-digested for the next run")
        return 1

    db.set_statuses(conn, [int(row["id"]) for row in leads], "digested")
    log.info("digest sent with %d lead(s) and marked as digested", len(leads))
    return 0


if __name__ == "__main__":
    sys.exit(main())
