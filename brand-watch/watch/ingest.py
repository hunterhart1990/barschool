"""Pull and normalize items from every configured source.

Every source ends up as a list of dicts shaped:
    {"url": str, "title": str, "summary": str, "source": str, "published_at": str|None}

RSS only in v1 — no headless browser, no scraping. A feed that fails is logged
and skipped; one dead feed never takes down a run.
"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote_plus

import feedparser
import httpx

from .config import get

log = logging.getLogger("brand-watch.ingest")

USER_AGENT = (
    "Mozilla/5.0 (compatible; nashville-brand-watch/1.0; "
    "+https://github.com/hunterhart1990/barschool)"
)

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class Source:
    name: str
    url: str


@dataclass
class IngestResult:
    """Items plus enough telemetry to tell a quiet news day from an outage."""

    items: list[dict[str, Any]]
    sources_polled: int = 0
    sources_failed: int = 0
    stale_skipped: int = 0

    @property
    def total_blackout(self) -> bool:
        """Every source we tried failed to fetch — treat as an error, not a quiet day."""
        return self.sources_polled > 0 and self.sources_failed == self.sources_polled


def build_sources(cfg: dict[str, Any]) -> list[Source]:
    """Expand config into a flat list of feeds to poll."""
    sources: list[Source] = []

    gn = get(cfg, "sources.google_news", {}) or {}
    if gn.get("enabled", False):
        template = gn.get(
            "url_template",
            "https://news.google.com/rss/search?q={query}&hl=en-US&gl=US&ceid=US:en",
        )
        for query in gn.get("queries", []) or []:
            sources.append(
                Source(
                    name=f"Google News: {query}",
                    url=template.format(query=quote_plus(str(query))),
                )
            )

    for feed in get(cfg, "sources.feeds", []) or []:
        if not isinstance(feed, dict) or not feed.get("enabled", False):
            continue
        if not feed.get("url"):
            log.warning("feed %r has no url; skipping", feed.get("name"))
            continue
        sources.append(Source(name=str(feed.get("name") or feed["url"]), url=feed["url"]))

    return sources


def clean_text(raw: str | None, max_chars: int) -> str:
    """Strip HTML tags and entities out of a feed summary, collapse whitespace."""
    if not raw:
        return ""
    text = _TAG_RE.sub(" ", raw)
    text = html.unescape(text)
    text = _WS_RE.sub(" ", text).strip()
    if len(text) > max_chars:
        text = text[:max_chars].rstrip() + "…"
    return text


def _parse_published(entry: Any) -> str | None:
    """Best-effort publication timestamp as ISO-8601 UTC."""
    for key in ("published_parsed", "updated_parsed"):
        parsed = getattr(entry, key, None) or (
            entry.get(key) if isinstance(entry, dict) else None
        )
        if parsed:
            try:
                dt = datetime(*parsed[:6], tzinfo=timezone.utc)
                return dt.isoformat(timespec="seconds")
            except (TypeError, ValueError):
                continue
    return None


def _fetch(url: str, timeout: int) -> bytes | None:
    """Fetch feed bytes. Local paths and file:// are allowed, for testing."""
    if url.startswith("file://") or (
        not url.startswith(("http://", "https://")) and Path(url).exists()
    ):
        path = Path(url[7:] if url.startswith("file://") else url)
        try:
            return path.read_bytes()
        except OSError as exc:
            log.warning("could not read local feed %s: %s", path, exc)
            return None

    try:
        response = httpx.get(
            url,
            timeout=timeout,
            follow_redirects=True,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/rss+xml, application/xml, text/xml, */*",
            },
        )
    except httpx.HTTPError as exc:
        # Network flakiness is expected and non-fatal; systemd runs us again.
        log.warning("fetch failed for %s: %s", url, exc)
        return None

    if response.status_code != 200:
        log.warning("fetch returned HTTP %s for %s", response.status_code, url)
        return None
    return response.content


def fetch_source(
    source: Source, cfg: dict[str, Any]
) -> tuple[list[dict[str, Any]], bool]:
    """Fetch and normalize a single feed.

    Returns (items, ok). `ok` is False only when the feed could not be fetched or
    parsed at all — an empty list with ok=True just means no matching stories,
    which is normal for a narrow Google News query.
    """
    timeout = int(get(cfg, "limits.http_timeout", 20))
    max_chars = int(get(cfg, "limits.max_summary_chars", 1200))

    payload = _fetch(source.url, timeout)
    if payload is None:
        return [], False

    parsed = feedparser.parse(payload)
    if getattr(parsed, "bozo", 0) and not parsed.entries:
        log.warning(
            "unparseable feed %s (%s)",
            source.name,
            getattr(parsed, "bozo_exception", "unknown error"),
        )
        return [], False

    items: list[dict[str, Any]] = []
    for entry in parsed.entries:
        url = (entry.get("link") or "").strip()
        title = clean_text(entry.get("title"), 300)
        if not url or not title:
            continue
        summary = clean_text(
            entry.get("summary") or entry.get("description") or "", max_chars
        )
        items.append(
            {
                "url": url,
                "title": title,
                "summary": summary,
                "source": source.name,
                "published_at": _parse_published(entry),
            }
        )
    return items, True


def _too_old(item: dict[str, Any], cutoff: datetime) -> bool:
    """Items with no timestamp are kept — better a stray old item than a miss."""
    published = item.get("published_at")
    if not published:
        return False
    try:
        dt = datetime.fromisoformat(published)
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt < cutoff


def fetch_all(cfg: dict[str, Any], max_age_days: int) -> IngestResult:
    """Poll every enabled source, drop stale items, de-duplicate within the run."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=int(max_age_days))
    sources = build_sources(cfg)
    log.info(
        "polling %d source(s), keeping items newer than %s days",
        len(sources),
        max_age_days,
    )

    result = IngestResult(items=[], sources_polled=len(sources))
    seen_in_run: set[str] = set()

    for source in sources:
        fetched, ok = fetch_source(source, cfg)
        if not ok:
            result.sources_failed += 1
        kept = 0
        for item in fetched:
            if _too_old(item, cutoff):
                result.stale_skipped += 1
                continue
            if item["url"] in seen_in_run:
                continue
            seen_in_run.add(item["url"])
            result.items.append(item)
            kept += 1
        log.info(
            "  %-55s %3d fetched, %3d fresh%s",
            source.name[:55],
            len(fetched),
            kept,
            "" if ok else "  [FETCH FAILED]",
        )

    log.info(
        "ingest complete: %d fresh item(s), %d skipped as stale, %d/%d source(s) failed",
        len(result.items),
        result.stale_skipped,
        result.sources_failed,
        result.sources_polled,
    )
    return result


def verify_sources(cfg: dict[str, Any]) -> Iterator[tuple[Source, int, str]]:
    """Yield (source, entry_count, note) for each source — powers verify-feeds."""
    timeout = int(get(cfg, "limits.http_timeout", 20))
    for source in build_sources(cfg):
        payload = _fetch(source.url, timeout)
        if payload is None:
            yield source, 0, "FAIL fetch failed (see log above)"
            continue
        parsed = feedparser.parse(payload)
        count = len(parsed.entries)
        if count == 0:
            note = "FAIL parsed but zero entries — set enabled: false"
        elif getattr(parsed, "bozo", 0):
            note = f"WARN entries found but feed is malformed ({getattr(parsed, 'bozo_exception', '')})"
        else:
            has_summary = any(
                (e.get("summary") or e.get("description")) for e in parsed.entries[:5]
            )
            note = "OK" if has_summary else "WARN headlines only, no summaries"
        yield source, count, note
