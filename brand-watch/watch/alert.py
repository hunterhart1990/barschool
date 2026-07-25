"""Instant ntfy pushes for hot leads.

Uses ntfy's JSON publish endpoint (POST to the server root) rather than the
header-based API, because titles carry company names and headers are latin-1
only — a restaurant with an accent in its name would otherwise fail to send.

Send failures are logged and reported as False, never raised. The caller leaves
such a lead at status='new' so the 8am digest still catches it.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Sequence

import httpx

from .config import get, require_env

log = logging.getLogger("brand-watch.alert")

# ntfy caps message bodies; stay well inside it.
MAX_MESSAGE_CHARS = 3800
MAX_TITLE_CHARS = 200


def send_ntfy(
    cfg: dict[str, Any],
    title: str,
    message: str,
    click: str | None = None,
    tags: Sequence[str] | None = None,
    priority: int | None = None,
) -> bool:
    """Publish one notification. Returns True on success."""
    try:
        topic = require_env("NTFY_TOPIC")
    except Exception as exc:
        log.error("cannot send notification: %s", exc)
        return False

    server = str(get(cfg, "ntfy.server", "https://ntfy.sh")).rstrip("/")
    payload: dict[str, Any] = {
        "topic": topic,
        "title": title[:MAX_TITLE_CHARS],
        "message": message[:MAX_MESSAGE_CHARS],
    }
    if click:
        payload["click"] = click
    if tags:
        payload["tags"] = list(tags)
    if priority:
        payload["priority"] = int(priority)

    headers = {}
    token = os.environ.get("NTFY_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        response = httpx.post(server, json=payload, headers=headers, timeout=20)
    except httpx.HTTPError as exc:
        log.warning("ntfy push failed: %s", exc)
        return False

    if response.status_code >= 300:
        log.warning(
            "ntfy push returned HTTP %s: %s",
            response.status_code,
            response.text[:200],
        )
        return False

    log.info("ntfy push sent: %s", payload["title"])
    return True


def format_alert(item: dict[str, Any], scored: dict[str, Any]) -> tuple[str, str]:
    """Build (title, body) for a hot lead.

    Title: company name + trigger type. Body: rationale + URL.
    """
    company = scored.get("company_name") or item.get("title") or "Unknown company"
    trigger = (scored.get("trigger_type") or "other").replace("_", " ")
    photo = int(scored.get("photo_score") or 0)
    web = int(scored.get("web_score") or 0)

    title = f"{company} — {trigger}"
    body = (
        f"{scored.get('rationale') or 'no rationale'}\n\n"
        f"photo {photo} / web {web}\n"
        f"{item.get('url', '')}"
    )
    return title, body


def send_lead_alert(
    cfg: dict[str, Any], item: dict[str, Any], scored: dict[str, Any]
) -> bool:
    title, body = format_alert(item, scored)
    return send_ntfy(
        cfg,
        title=title,
        message=body,
        click=item.get("url") or None,
        tags=["fire"],
        priority=int(get(cfg, "ntfy.priority_alert", 4)),
    )
