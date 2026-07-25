"""Builds and sends the daily digest.

One Claude call formats the lead lines. If that call fails for any reason we
fall back to a deterministic local formatter — a digest that reads slightly
plainer is much better than no digest.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence
from zoneinfo import ZoneInfo

import anthropic

from . import alert
from .config import get, resolve_path

log = logging.getLogger("brand-watch.digest")


def lead_to_payload(row: sqlite3.Row) -> dict[str, Any]:
    """Shape a lead row for the formatting call."""
    return {
        "company_name": row["company_name"],
        "trigger_type": row["trigger_type"],
        "score": max(int(row["photo_score"]), int(row["web_score"])),
        "photo_score": int(row["photo_score"]),
        "web_score": int(row["web_score"]),
        "rationale": row["rationale"],
        "url": row["url"],
        "title": row["title"],
        "already_alerted": row["status"] == "alerted",
    }


def local_digest(leads: Sequence[sqlite3.Row]) -> str:
    """Deterministic fallback formatter — same line shape as the Claude version."""
    lines = []
    for row in sorted(
        leads,
        key=lambda r: max(int(r["photo_score"]), int(r["web_score"])),
        reverse=True,
    ):
        payload = lead_to_payload(row)
        prefix = "[ALERTED] " if payload["already_alerted"] else ""
        company = payload["company_name"] or payload["title"]
        trigger = (payload["trigger_type"] or "other").replace("_", " ")
        lines.append(
            f"{prefix}{company} — {trigger} — {payload['score']} — "
            f"{payload['rationale']} — {payload['url']}"
        )
    return "\n".join(lines)


def _response_text(message: Any) -> str:
    return "\n".join(
        block.text
        for block in getattr(message, "content", [])
        if getattr(block, "type", None) == "text"
    )


def build_digest(
    client: anthropic.Anthropic | None,
    cfg: dict[str, Any],
    leads: Sequence[sqlite3.Row],
) -> str:
    """Format the digest body. Falls back to local formatting on any failure."""
    if not leads:
        return ""

    system_prompt = get(cfg, "digest.system_prompt")
    if client is None or not system_prompt:
        return local_digest(leads)

    payload = json.dumps([lead_to_payload(row) for row in leads], indent=2)

    try:
        message = client.messages.create(
            model=get(cfg, "anthropic.model", "claude-sonnet-4-6"),
            max_tokens=int(get(cfg, "anthropic.digest_max_tokens", 1500)),
            system=system_prompt,
            messages=[{"role": "user", "content": payload}],
        )
    except Exception as exc:
        log.warning("digest formatting call failed (%s); using local formatter", exc)
        return local_digest(leads)

    text = _response_text(message).strip()
    if not text:
        log.warning("digest formatting call returned no text; using local formatter")
        return local_digest(leads)
    return text


def digest_title(cfg: dict[str, Any], count: int) -> str:
    tz = ZoneInfo(str(get(cfg, "timezone", "America/Chicago")))
    now = datetime.now(tz)
    today = f"{now.strftime('%b')} {now.day}"
    plural = "lead" if count == 1 else "leads"
    return f"Brand Watch — {count} {plural} ({today})"


def append_log(cfg: dict[str, Any], title: str, body: str) -> None:
    """Append the digest to the log file, so there's a record off the phone."""
    log_setting = get(cfg, "logging.digest_log")
    if not log_setting:
        return
    path: Path = resolve_path(cfg, str(log_setting))
    path.parent.mkdir(parents=True, exist_ok=True)
    tz = ZoneInfo(str(get(cfg, "timezone", "America/Chicago")))
    stamp = datetime.now(tz).isoformat(timespec="seconds")
    try:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"\n===== {stamp} — {title} =====\n{body}\n")
    except OSError as exc:
        log.warning("could not write digest log %s: %s", path, exc)


def send_digest(cfg: dict[str, Any], title: str, body: str) -> bool:
    return alert.send_ntfy(
        cfg,
        title=title,
        message=body,
        tags=["newspaper"],
        priority=int(get(cfg, "ntfy.priority_digest", 3)),
    )
