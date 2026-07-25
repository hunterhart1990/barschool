"""SQLite-backed seen-item tracking.

The point of this module is cost: scoring costs money, so an item is checked
against `seen_urls` before it ever reaches the Claude API. A URL is recorded as
seen at the moment its lead row is written — including when scoring failed —
so a flaky API call can't cause the same item to be re-scored on a loop.
Use `main.py rescore` to deliberately retry those.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

from . import db

log = logging.getLogger("brand-watch.dedupe")


def filter_new(
    conn: sqlite3.Connection, items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Drop items whose URL we've already scored."""
    already = db.seen_urls(conn)
    fresh = [item for item in items if item["url"] not in already]
    log.info(
        "dedupe: %d item(s) in, %d new, %d already seen",
        len(items),
        len(fresh),
        len(items) - len(fresh),
    )
    return fresh


def apply_cost_guard(
    items: list[dict[str, Any]], max_items: int
) -> tuple[list[dict[str, Any]], int]:
    """Cap how many items a single run will score.

    Newest first, so when we're over the cap the items we drop are the oldest.
    Dropped items are NOT marked seen — they get picked up next run.
    """
    if max_items <= 0 or len(items) <= max_items:
        return items, 0

    ordered = sorted(items, key=lambda i: i.get("published_at") or "", reverse=True)
    deferred = len(ordered) - max_items
    log.warning(
        "cost guard: %d new item(s) exceeds max_items_scored_per_run=%d; "
        "deferring %d oldest to the next run",
        len(ordered),
        max_items,
        deferred,
    )
    return ordered[:max_items], deferred
