"""SQLite schema and helpers.

Two tables:
  leads      — one row per item we've scored. `url` is the dedupe key.
  seen_urls  — cheap "have we paid to score this?" check, so we never
               spend a second API call on the same URL.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

TRIGGER_TYPES = (
    "agency_win",
    "funding",
    "opening",
    "launch",
    "rebrand",
    "expansion",
    "other",
)

STATUSES = ("new", "alerted", "digested", "dismissed", "contacted")

SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    url           TEXT    NOT NULL UNIQUE,
    title         TEXT    NOT NULL,
    source        TEXT    NOT NULL,
    published_at  TEXT,
    raw_summary   TEXT,
    company_name  TEXT,
    trigger_type  TEXT,
    photo_score   INTEGER NOT NULL DEFAULT 0,
    web_score     INTEGER NOT NULL DEFAULT 0,
    rationale     TEXT,
    status        TEXT    NOT NULL DEFAULT 'new',
    created_at    TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_leads_created_at ON leads (created_at);
CREATE INDEX IF NOT EXISTS idx_leads_status     ON leads (status);

CREATE TABLE IF NOT EXISTS seen_urls (
    url           TEXT PRIMARY KEY,
    first_seen_at TEXT NOT NULL
);
"""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def utcnow_iso() -> str:
    return utcnow().isoformat(timespec="seconds")


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open (creating if needed) the database and ensure the schema exists."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def is_first_run(conn: sqlite3.Connection) -> bool:
    """True when we have never scored anything — used to bound the backfill."""
    row = conn.execute("SELECT 1 FROM seen_urls LIMIT 1").fetchone()
    return row is None


def is_seen(conn: sqlite3.Connection, url: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM seen_urls WHERE url = ? LIMIT 1", (url,)
    ).fetchone()
    return row is not None


def seen_urls(conn: sqlite3.Connection) -> set[str]:
    """All URLs we've already scored. One query beats N round trips per run."""
    return {r[0] for r in conn.execute("SELECT url FROM seen_urls")}


def mark_seen(conn: sqlite3.Connection, url: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO seen_urls (url, first_seen_at) VALUES (?, ?)",
        (url, utcnow_iso()),
    )


def insert_lead(
    conn: sqlite3.Connection,
    item: dict[str, Any],
    scored: dict[str, Any],
    status: str = "new",
) -> int | None:
    """Insert a scored item and mark its URL seen, atomically.

    Returns the new lead id, or None if the URL was already present (a race or
    the same story arriving twice in one run).
    """
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO leads (
            url, title, source, published_at, raw_summary,
            company_name, trigger_type, photo_score, web_score,
            rationale, status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            item["url"],
            item["title"],
            item["source"],
            item.get("published_at"),
            item.get("summary"),
            scored.get("company_name"),
            scored.get("trigger_type"),
            int(scored.get("photo_score") or 0),
            int(scored.get("web_score") or 0),
            scored.get("rationale"),
            status,
            utcnow_iso(),
        ),
    )
    mark_seen(conn, item["url"])
    conn.commit()
    if cur.rowcount == 0:
        return None
    return int(cur.lastrowid)


def set_status(conn: sqlite3.Connection, lead_id: int, status: str) -> None:
    if status not in STATUSES:
        raise ValueError(f"unknown status: {status}")
    conn.execute("UPDATE leads SET status = ? WHERE id = ?", (status, lead_id))
    conn.commit()


def set_statuses(conn: sqlite3.Connection, lead_ids: Iterable[int], status: str) -> None:
    if status not in STATUSES:
        raise ValueError(f"unknown status: {status}")
    ids = [(status, int(i)) for i in lead_ids]
    if not ids:
        return
    conn.executemany("UPDATE leads SET status = ? WHERE id = ?", ids)
    conn.commit()


def get_lead(conn: sqlite3.Connection, lead_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()


def leads_for_digest(
    conn: sqlite3.Connection, hours: int, min_score: int
) -> list[sqlite3.Row]:
    """Leads created in the last `hours` whose best score clears `min_score`.

    Includes leads already pushed as instant alerts — the digest labels them
    rather than hiding them. Excludes leads already digested (so a re-run of the
    digest job doesn't repeat a list you've read) and ones you've explicitly
    acted on by dismissing or contacting them.
    """
    since = (utcnow() - timedelta(hours=hours)).isoformat(timespec="seconds")
    return list(
        conn.execute(
            """
            SELECT * FROM leads
             WHERE created_at >= ?
               AND MAX(photo_score, web_score) >= ?
               AND status NOT IN ('digested', 'dismissed', 'contacted')
             ORDER BY MAX(photo_score, web_score) DESC, created_at DESC
            """,
            (since, int(min_score)),
        )
    )


def failed_scorings(conn: sqlite3.Connection, limit: int) -> list[sqlite3.Row]:
    """Leads whose scoring call errored out, for `main.py rescore`."""
    return list(
        conn.execute(
            """
            SELECT * FROM leads
             WHERE rationale = 'scoring failed'
             ORDER BY created_at DESC
             LIMIT ?
            """,
            (int(limit),),
        )
    )


def update_scores(
    conn: sqlite3.Connection, lead_id: int, scored: dict[str, Any]
) -> None:
    conn.execute(
        """
        UPDATE leads
           SET company_name = ?, trigger_type = ?, photo_score = ?,
               web_score = ?, rationale = ?
         WHERE id = ?
        """,
        (
            scored.get("company_name"),
            scored.get("trigger_type"),
            int(scored.get("photo_score") or 0),
            int(scored.get("web_score") or 0),
            scored.get("rationale"),
            int(lead_id),
        ),
    )
    conn.commit()


def stats(conn: sqlite3.Connection) -> dict[str, int]:
    total = conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
    seen = conn.execute("SELECT COUNT(*) FROM seen_urls").fetchone()[0]
    by_status = {
        row[0]: row[1]
        for row in conn.execute("SELECT status, COUNT(*) FROM leads GROUP BY status")
    }
    out = {"leads": total, "seen_urls": seen}
    out.update({f"status_{k}": v for k, v in by_status.items()})
    return out
