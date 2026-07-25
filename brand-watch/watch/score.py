"""Claude API scoring — one call per new item.

The model is asked for JSON only. Because that's a promise and not a guarantee,
`parse_scoring_json` is deliberately paranoid: it strips code fences, hunts for
the outermost JSON object, coerces and clamps every field, and on failure
returns a zero-score record with rationale "scoring failed" instead of raising.
A malformed response must never take down a run.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import anthropic

from .config import get
from .db import TRIGGER_TYPES

log = logging.getLogger("brand-watch.score")

_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)

FAILED = {
    "company_name": None,
    "trigger_type": "other",
    "photo_score": 0,
    "web_score": 0,
    "rationale": "scoring failed",
}


def build_client() -> anthropic.Anthropic:
    """Anthropic client. Reads ANTHROPIC_API_KEY from the environment."""
    return anthropic.Anthropic()


def _clamp_score(value: Any) -> int:
    try:
        score = int(round(float(value)))
    except (TypeError, ValueError):
        return 0
    return max(0, min(100, score))


def _clean_str(value: Any, max_len: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    value = value.strip()
    if not value or value.lower() in {"null", "none", "n/a", "unknown"}:
        return None
    return value[:max_len]


def _extract_json_object(text: str) -> str | None:
    """Pull the outermost {...} out of a response, fences or prose notwithstanding."""
    stripped = _FENCE_RE.sub("", text.strip())
    start = stripped.find("{")
    if start == -1:
        return None
    depth = 0
    in_string = False
    escaped = False
    for idx in range(start, len(stripped)):
        ch = stripped[idx]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return stripped[start : idx + 1]
    return None


def parse_scoring_json(text: str) -> dict[str, Any]:
    """Parse a scoring response into a validated record. Never raises."""
    candidate = _extract_json_object(text or "")
    if candidate is None:
        log.warning("no JSON object found in scoring response: %r", (text or "")[:200])
        return dict(FAILED)

    try:
        data = json.loads(candidate)
    except json.JSONDecodeError as exc:
        log.warning("scoring response was not valid JSON (%s): %r", exc, candidate[:200])
        return dict(FAILED)

    if not isinstance(data, dict):
        log.warning("scoring response JSON was not an object: %r", candidate[:200])
        return dict(FAILED)

    trigger = _clean_str(data.get("trigger_type"), 40)
    trigger = trigger.lower().replace(" ", "_") if trigger else "other"
    if trigger not in TRIGGER_TYPES:
        log.debug("unrecognized trigger_type %r, recording as 'other'", trigger)
        trigger = "other"

    return {
        "company_name": _clean_str(data.get("company_name"), 200),
        "trigger_type": trigger,
        "photo_score": _clamp_score(data.get("photo_score")),
        "web_score": _clamp_score(data.get("web_score")),
        "rationale": _clean_str(data.get("rationale"), 400) or "no rationale returned",
    }


def _response_text(message: Any) -> str:
    """Join the text blocks of a Messages API response."""
    parts = [
        block.text
        for block in getattr(message, "content", [])
        if getattr(block, "type", None) == "text"
    ]
    return "\n".join(parts)


def format_item(item: dict[str, Any]) -> str:
    return (
        f"Title: {item.get('title', '')}\n"
        f"Source: {item.get('source', '')}\n"
        f"Published: {item.get('published_at') or 'unknown'}\n"
        f"URL: {item.get('url', '')}\n"
        f"Summary: {item.get('summary') or '(no summary in feed)'}"
    )


def score_item(
    client: anthropic.Anthropic, cfg: dict[str, Any], item: dict[str, Any]
) -> dict[str, Any]:
    """Score one item. Returns the FAILED record on any API or parse error."""
    model = get(cfg, "anthropic.model", "claude-sonnet-4-6")
    max_tokens = int(get(cfg, "anthropic.scoring_max_tokens", 500))
    system_prompt = get(cfg, "scoring.system_prompt")
    if not system_prompt:
        log.error("scoring.system_prompt is missing from config")
        return dict(FAILED)

    try:
        message = client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=system_prompt,
            messages=[{"role": "user", "content": format_item(item)}],
        )
    except anthropic.APIError as exc:
        log.warning("scoring API error for %s: %s", item.get("url"), exc)
        return dict(FAILED)
    except Exception as exc:  # network stack, timeouts, anything else
        log.warning("scoring failed for %s: %s", item.get("url"), exc)
        return dict(FAILED)

    if getattr(message, "stop_reason", None) == "max_tokens":
        log.warning(
            "scoring response hit max_tokens for %s; raise "
            "anthropic.scoring_max_tokens if this recurs",
            item.get("url"),
        )

    return parse_scoring_json(_response_text(message))


def best_score(scored: dict[str, Any]) -> int:
    return max(int(scored.get("photo_score") or 0), int(scored.get("web_score") or 0))
