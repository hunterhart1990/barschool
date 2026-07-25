#!/usr/bin/env python3
"""Nashville Brand Watch — main entry point.

    python main.py run                 ingest -> dedupe -> score -> route
    python main.py run --dry-run       same, but score nothing and push nothing
    python main.py pitch <lead_id>     draft an outreach email to stdout
    python main.py show <lead_id>      print one stored lead
    python main.py list                recent leads worth looking at
    python main.py status <id> <state> set a lead's status (e.g. contacted)
    python main.py verify-feeds        check every configured feed is usable
    python main.py test-alert          send one fake hot lead to ntfy
    python main.py rescore             retry items whose scoring call failed
    python main.py stats               row counts

Nothing in here contacts a lead. Outreach is drafted, printed, and left to you.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from typing import Any

from watch import alert, db, dedupe, digest, ingest, pitch, score
from watch.config import (
    ConfigError,
    get,
    load_config,
    require_env,
    resolve_path,
    setup_logging,
)


def open_db(cfg: dict[str, Any]) -> sqlite3.Connection:
    return db.connect(resolve_path(cfg, str(get(cfg, "database.path", "data/leads.db"))))


# --------------------------------------------------------------------------- run


def cmd_run(cfg: dict[str, Any], args: argparse.Namespace, log: Any) -> int:
    conn = open_db(cfg)

    first_run = db.is_first_run(conn)
    max_age = int(
        get(cfg, "limits.first_run_max_age_days", 7)
        if first_run
        else get(cfg, "limits.max_age_days", 7)
    )
    if first_run:
        log.info("first run (empty database) — bounding backfill to %d days", max_age)

    result = ingest.fetch_all(cfg, max_age_days=max_age)

    if result.total_blackout:
        # Every source failed. Almost certainly our network or DNS rather than a
        # quiet news day, so exit non-zero: systemd's Restart=on-failure gives us
        # a retry in a couple of minutes instead of waiting for the next cycle.
        log.error(
            "all %d source(s) failed to fetch — treating as an outage",
            result.sources_polled,
        )
        return 1

    if not result.items:
        log.info("nothing ingested; done")
        return 0

    fresh = dedupe.filter_new(conn, result.items)
    if not fresh:
        log.info("no new items to score; done")
        return 0

    to_score, deferred = dedupe.apply_cost_guard(
        fresh, int(get(cfg, "limits.max_items_scored_per_run", 40))
    )

    if args.dry_run:
        log.info("--dry-run: would score %d item(s) (0 API calls made)", len(to_score))
        for item in to_score:
            print(f"  {item['published_at'] or '?'}  {item['title']}")
            print(f"      {item['source']}")
            print(f"      {item['url']}")
        return 0

    alert_threshold = int(get(cfg, "thresholds.alert_threshold", 80))
    digest_threshold = int(get(cfg, "thresholds.digest_threshold", 50))

    try:
        client = score.build_client()
    except Exception as exc:
        log.error("could not build Anthropic client: %s", exc)
        return 1

    counts = {"scored": 0, "alerted": 0, "held": 0, "filed": 0, "failed": 0, "dupe": 0}

    for item in to_score:
        scored = score.score_item(client, cfg, item)
        counts["scored"] += 1
        if scored["rationale"] == "scoring failed":
            counts["failed"] += 1

        best = score.best_score(scored)
        # Only claim 'alerted' once the push actually lands; a failed push
        # leaves the lead at 'new' so the digest still surfaces it.
        lead_id = db.insert_lead(conn, item, scored, status="new")
        if lead_id is None:
            counts["dupe"] += 1
            continue

        if best >= alert_threshold:
            if alert.send_lead_alert(cfg, item, scored):
                db.set_status(conn, lead_id, "alerted")
                counts["alerted"] += 1
            else:
                log.warning(
                    "lead %d scored %d but the push failed; left at 'new' for the digest",
                    lead_id,
                    best,
                )
                counts["held"] += 1
        elif best >= digest_threshold:
            counts["held"] += 1
        else:
            counts["filed"] += 1

        log.info(
            "lead %-5s %3d  %-11s %s",
            lead_id,
            best,
            scored["trigger_type"],
            (scored["company_name"] or item["title"])[:70],
        )

    log.info(
        "run complete: %d scored (%d alerted, %d held for digest, %d filed below "
        "threshold, %d scoring failures, %d duplicates)%s",
        counts["scored"],
        counts["alerted"],
        counts["held"],
        counts["filed"],
        counts["failed"],
        counts["dupe"],
        f", {deferred} deferred to next run" if deferred else "",
    )
    return 0


# ------------------------------------------------------------------------- pitch


def cmd_pitch(cfg: dict[str, Any], args: argparse.Namespace, log: Any) -> int:
    conn = open_db(cfg)
    row = db.get_lead(conn, args.lead_id)
    if row is None:
        log.error("no lead with id %s", args.lead_id)
        return 1

    try:
        client = score.build_client()
        draft = pitch.draft_pitch(client, cfg, row)
    except Exception as exc:
        log.error("could not draft pitch: %s", exc)
        return 1

    best = max(int(row["photo_score"]), int(row["web_score"]))
    print(f"# lead {row['id']} — {row['company_name'] or row['title']}")
    print(f"# {row['trigger_type']} — photo {row['photo_score']} / web {row['web_score']} (best {best})")
    print(f"# {row['url']}")
    print(f"# nothing has been sent. mark it: python main.py status {row['id']} contacted")
    print()
    print(draft)
    return 0


# -------------------------------------------------------------------- inspection


def cmd_show(cfg: dict[str, Any], args: argparse.Namespace, log: Any) -> int:
    conn = open_db(cfg)
    row = db.get_lead(conn, args.lead_id)
    if row is None:
        log.error("no lead with id %s", args.lead_id)
        return 1
    for key in row.keys():
        print(f"{key:>14}: {row[key]}")
    return 0


def cmd_list(cfg: dict[str, Any], args: argparse.Namespace, log: Any) -> int:
    conn = open_db(cfg)
    rows = conn.execute(
        """
        SELECT * FROM leads
         WHERE MAX(photo_score, web_score) >= ?
         ORDER BY created_at DESC
         LIMIT ?
        """,
        (int(args.min_score), int(args.limit)),
    ).fetchall()
    if not rows:
        print("no leads at or above that score yet")
        return 0
    for row in rows:
        best = max(int(row["photo_score"]), int(row["web_score"]))
        print(
            f"{row['id']:>5}  {best:>3}  {row['status']:<9} "
            f"{(row['company_name'] or row['title'])[:60]}"
        )
    return 0


def cmd_status(cfg: dict[str, Any], args: argparse.Namespace, log: Any) -> int:
    conn = open_db(cfg)
    if db.get_lead(conn, args.lead_id) is None:
        log.error("no lead with id %s", args.lead_id)
        return 1
    try:
        db.set_status(conn, args.lead_id, args.new_status)
    except ValueError as exc:
        log.error("%s (valid: %s)", exc, ", ".join(db.STATUSES))
        return 1
    print(f"lead {args.lead_id} -> {args.new_status}")
    return 0


def cmd_stats(cfg: dict[str, Any], args: argparse.Namespace, log: Any) -> int:
    conn = open_db(cfg)
    for key, value in db.stats(conn).items():
        print(f"{key:>18}: {value}")
    return 0


# ------------------------------------------------------------------ diagnostics


def cmd_verify_feeds(cfg: dict[str, Any], args: argparse.Namespace, log: Any) -> int:
    print("Checking configured sources. Set enabled: false in config.yaml for FAILs.\n")
    failures = 0
    for source, count, note in ingest.verify_sources(cfg):
        if note.startswith("FAIL"):
            failures += 1
        print(f"{note:<62} {count:>4} entries  {source.name}")
    print()
    if failures:
        print(f"{failures} source(s) failed. Google News queries returning 0 entries")
        print("are usually fine — that query just has no recent matches.")
    return 0


def cmd_test_alert(cfg: dict[str, Any], args: argparse.Namespace, log: Any) -> int:
    """Push a fake hot lead, to prove the ntfy path end to end. Writes nothing."""
    item = {
        "url": "https://example.com/brand-watch-test",
        "title": "TEST — Brand Watch notification check",
        "summary": "Synthetic item. Nothing was ingested or stored.",
        "source": "test-alert",
        "published_at": None,
    }
    scored = {
        "company_name": "TEST Nashville Coffee Roasters",
        "trigger_type": "opening",
        "photo_score": 91,
        "web_score": 84,
        "rationale": "Synthetic test lead — if you can read this, instant alerts work.",
    }
    if alert.send_lead_alert(cfg, item, scored):
        print("test push sent — check your ntfy topic")
        return 0
    print("test push FAILED — check NTFY_TOPIC and the log above", file=sys.stderr)
    return 1


def cmd_rescore(cfg: dict[str, Any], args: argparse.Namespace, log: Any) -> int:
    """Retry leads whose scoring call failed (network blip, API error, bad JSON)."""
    conn = open_db(cfg)
    rows = db.failed_scorings(conn, args.limit)
    if not rows:
        print("no leads with failed scoring")
        return 0

    try:
        client = score.build_client()
    except Exception as exc:
        log.error("could not build Anthropic client: %s", exc)
        return 1

    alert_threshold = int(get(cfg, "thresholds.alert_threshold", 80))
    fixed = 0
    for row in rows:
        item = {
            "url": row["url"],
            "title": row["title"],
            "summary": row["raw_summary"],
            "source": row["source"],
            "published_at": row["published_at"],
        }
        scored = score.score_item(client, cfg, item)
        if scored["rationale"] == "scoring failed":
            log.warning("lead %s still failing to score", row["id"])
            continue
        db.update_scores(conn, int(row["id"]), scored)
        fixed += 1
        best = score.best_score(scored)
        log.info("lead %s rescored: %d (%s)", row["id"], best, scored["trigger_type"])
        if best >= alert_threshold and row["status"] == "new":
            if alert.send_lead_alert(cfg, item, scored):
                db.set_status(conn, int(row["id"]), "alerted")

    print(f"rescored {fixed} of {len(rows)} lead(s)")
    return 0


# --------------------------------------------------------------------------- cli


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="main.py",
        description="Nashville Brand Watch — news sweep and lead scoring.",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    parser.add_argument("-c", "--config", default=None, help="path to config.yaml")
    sub = parser.add_subparsers(dest="command")

    p_run = sub.add_parser("run", help="ingest, dedupe, score, and route (default)")
    p_run.add_argument(
        "--dry-run",
        action="store_true",
        help="show what would be scored; makes no API calls and sends nothing",
    )
    p_run.set_defaults(func=cmd_run)

    p_pitch = sub.add_parser("pitch", help="draft an outreach email for one lead")
    p_pitch.add_argument("lead_id", type=int)
    p_pitch.set_defaults(func=cmd_pitch)

    p_show = sub.add_parser("show", help="print one stored lead")
    p_show.add_argument("lead_id", type=int)
    p_show.set_defaults(func=cmd_show)

    p_list = sub.add_parser("list", help="list recent leads")
    p_list.add_argument("--min-score", type=int, default=50)
    p_list.add_argument("--limit", type=int, default=25)
    p_list.set_defaults(func=cmd_list)

    p_status = sub.add_parser("status", help="set a lead's status")
    p_status.add_argument("lead_id", type=int)
    p_status.add_argument("new_status", choices=db.STATUSES)
    p_status.set_defaults(func=cmd_status)

    sub.add_parser("stats", help="row counts").set_defaults(func=cmd_stats)
    sub.add_parser("verify-feeds", help="check every configured feed").set_defaults(
        func=cmd_verify_feeds
    )
    sub.add_parser("test-alert", help="send one fake hot lead to ntfy").set_defaults(
        func=cmd_test_alert
    )

    p_rescore = sub.add_parser("rescore", help="retry leads whose scoring failed")
    p_rescore.add_argument("--limit", type=int, default=40)
    p_rescore.set_defaults(func=cmd_rescore)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # Bare `python main.py` behaves as `run`, which is what systemd invokes.
    if not getattr(args, "command", None):
        args = parser.parse_args((argv or []) + ["run"])

    log = setup_logging(args.verbose)
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        log.error("%s", exc)
        return 1

    try:
        return int(args.func(cfg, args, log))
    except KeyboardInterrupt:
        log.warning("interrupted")
        return 130
    except ConfigError as exc:
        log.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
