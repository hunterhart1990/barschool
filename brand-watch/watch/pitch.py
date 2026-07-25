"""Pitch drafting — one Claude call, output to stdout for copy/paste.

Deliberately manual. Nothing here sends anything: it prints a draft and exits.
Marking a lead as contacted is a separate, explicit command.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

import anthropic

from .config import get

log = logging.getLogger("brand-watch.pitch")


def _response_text(message: Any) -> str:
    return "\n".join(
        block.text
        for block in getattr(message, "content", [])
        if getattr(block, "type", None) == "text"
    )


def format_lead(row: sqlite3.Row) -> str:
    return (
        f"Company: {row['company_name'] or '(not identified — infer from the title)'}\n"
        f"Trigger type: {row['trigger_type']}\n"
        f"photo_score: {row['photo_score']}\n"
        f"web_score: {row['web_score']}\n"
        f"Why this is a lead: {row['rationale']}\n"
        f"Headline: {row['title']}\n"
        f"Source: {row['source']}\n"
        f"Published: {row['published_at'] or 'unknown'}\n"
        f"URL: {row['url']}\n"
        f"Article summary: {row['raw_summary'] or '(none)'}"
    )


def draft_pitch(
    client: anthropic.Anthropic, cfg: dict[str, Any], row: sqlite3.Row
) -> str:
    """Draft an outreach email for one lead. Raises on API failure.

    This is interactive and human-invoked, so an error should be visible
    immediately rather than swallowed the way the batch paths do.
    """
    system_prompt = get(cfg, "pitch.system_prompt")
    if not system_prompt:
        raise RuntimeError("pitch.system_prompt is missing from config")

    message = client.messages.create(
        model=get(cfg, "anthropic.model", "claude-sonnet-4-6"),
        max_tokens=int(get(cfg, "anthropic.pitch_max_tokens", 800)),
        system=system_prompt,
        messages=[{"role": "user", "content": format_lead(row)}],
    )
    return _response_text(message).strip()
