#!/usr/bin/env python3
"""Offline smoke test — exercises the whole pipeline with no network calls.

Run from the project root:

    .venv/bin/python tests/smoke_test.py

Uses a local RSS fixture instead of live feeds and a stub in place of the
Anthropic client, so it verifies ingest, dedupe, JSON parsing, routing,
digest formatting, and the DB layer without spending a cent. This is the
first thing to run after changing anything.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from watch import alert, db, dedupe, digest, ingest, score  # noqa: E402
from watch.config import load_config  # noqa: E402

FIXTURE = PROJECT_ROOT / "tests" / "fixtures" / "sample_feed.xml"

passed = 0
failed: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    global passed
    if condition:
        passed += 1
        print(f"  PASS  {label}")
    else:
        failed.append(label)
        print(f"  FAIL  {label}{('  — ' + detail) if detail else ''}")


class StubMessage:
    """Mimics the shape main code reads off a Messages API response."""

    def __init__(self, text: str, stop_reason: str = "end_turn") -> None:
        self.content = [type("Block", (), {"type": "text", "text": text})()]
        self.stop_reason = stop_reason


class StubClient:
    """Returns canned scoring JSON keyed off the item title."""

    def __init__(self) -> None:
        self.calls = 0
        self.messages = self

    def create(self, **kwargs):  # noqa: ANN003
        self.calls += 1
        content = kwargs["messages"][0]["content"]

        # The digest call sends a JSON array, not an item block.
        if content.lstrip().startswith("["):
            return StubMessage("STUB DIGEST LINE 1\nSTUB DIGEST LINE 2")

        if "Hot Chicken" in content:
            # Deliberately fenced + chatty, to prove defensive parsing works.
            return StubMessage(
                'Here you go:\n```json\n{"company_name": "Hot Chicken Collective", '
                '"trigger_type": "expansion", "photo_score": 88, "web_score": 55, '
                '"rationale": "New location needs interiors and food photography."}\n```'
            )
        if "Cadence" in content:
            return StubMessage(
                '{"company_name": "Cadence", "trigger_type": "funding", '
                '"photo_score": 64, "web_score": 71, '
                '"rationale": "Post-funding brand refresh is likely."}'
            )
        if "stormwater" in content.lower():
            return StubMessage(
                '{"company_name": null, "trigger_type": "other", '
                '"photo_score": 2, "web_score": 0, '
                '"rationale": "Government news with no identifiable company."}'
            )
        return StubMessage("this is not json at all")


def main() -> int:
    print("\n=== config ===")
    cfg = load_config()
    check("config.yaml loads", isinstance(cfg, dict))
    check("scoring prompt present", bool(cfg.get("scoring", {}).get("system_prompt")))
    check("alert threshold is 80", cfg["thresholds"]["alert_threshold"] == 80)
    check("digest threshold is 50", cfg["thresholds"]["digest_threshold"] == 50)
    check("cost guard is 40", cfg["limits"]["max_items_scored_per_run"] == 40)
    check("model is claude-sonnet-4-6", cfg["anthropic"]["model"] == "claude-sonnet-4-6")

    print("\n=== google news url building ===")
    sources = ingest.build_sources(cfg)
    gn = [s for s in sources if s.name.startswith("Google News")]
    check("8 google news queries configured", len(gn) == 8, f"got {len(gn)}")
    check(
        "query is url-encoded",
        all(" " not in s.url and '"' not in s.url for s in gn),
        "found a raw space or quote in a built URL",
    )
    check(
        "url matches the documented format",
        gn[0].url.startswith("https://news.google.com/rss/search?q=")
        and gn[0].url.endswith("&hl=en-US&gl=US&ceid=US:en"),
        gn[0].url,
    )

    print("\n=== ingest + normalization (local fixture) ===")
    test_cfg = dict(cfg)
    test_cfg["sources"] = {
        "google_news": {"enabled": False, "queries": []},
        "feeds": [{"name": "Fixture", "url": str(FIXTURE), "enabled": True}],
    }
    ingested = ingest.fetch_all(test_cfg, max_age_days=7)
    items = ingested.items
    check("3 fresh items kept", len(items) == 3, f"got {len(items)}: {[i['title'][:30] for i in items]}")
    check("1 stale item counted", ingested.stale_skipped == 1, str(ingested.stale_skipped))
    check("fixture source did not fail", ingested.sources_failed == 0)
    check("no blackout when the feed works", ingested.total_blackout is False)
    check(
        "stale item dropped",
        all("Ancient news" not in i["title"] for i in items),
    )
    check(
        "empty-title item dropped",
        all(i["url"] != "https://example.com/no-title" for i in items),
    )
    check(
        "html stripped from summary",
        all("<p>" not in (i["summary"] or "") for i in items),
    )
    check(
        "every item has the normalized shape",
        all({"url", "title", "summary", "source", "published_at"} <= set(i) for i in items),
    )
    check(
        "published_at parsed to iso",
        any((i["published_at"] or "").startswith("2026-07-24") for i in items),
        str([i["published_at"] for i in items]),
    )

    print("\n=== defensive json parsing ===")
    check(
        "fenced json parses",
        score.parse_scoring_json('```json\n{"photo_score": 70, "web_score": 10}\n```')[
            "photo_score"
        ]
        == 70,
    )
    check(
        "prose around json parses",
        score.parse_scoring_json('Sure!\n{"photo_score": 5}\nHope that helps.')[
            "photo_score"
        ]
        == 5,
    )
    check(
        "nested braces parse",
        score.parse_scoring_json('{"rationale": "a {b} c", "photo_score": 9}')[
            "rationale"
        ]
        == "a {b} c",
    )
    check(
        "garbage yields scoring failed",
        score.parse_scoring_json("no json here")["rationale"] == "scoring failed",
    )
    check("empty string yields scoring failed", score.parse_scoring_json("")["rationale"] == "scoring failed")
    check(
        "truncated json yields scoring failed",
        score.parse_scoring_json('{"photo_score": 80, "rationale": "cut off')["rationale"]
        == "scoring failed",
    )
    check(
        "scores clamp above 100",
        score.parse_scoring_json('{"photo_score": 900}')["photo_score"] == 100,
    )
    check(
        "scores clamp below 0",
        score.parse_scoring_json('{"photo_score": -20}')["photo_score"] == 0,
    )
    check(
        "string scores coerce",
        score.parse_scoring_json('{"photo_score": "82"}')["photo_score"] == 82,
    )
    check(
        "bogus trigger becomes other",
        score.parse_scoring_json('{"trigger_type": "wild_guess"}')["trigger_type"]
        == "other",
    )
    check(
        "valid trigger survives",
        score.parse_scoring_json('{"trigger_type": "agency_win"}')["trigger_type"]
        == "agency_win",
    )
    check(
        'literal "null" company becomes None',
        score.parse_scoring_json('{"company_name": "null"}')["company_name"] is None,
    )

    print("\n=== db, dedupe, routing ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = db.connect(db_path)
        check("schema creates", db.is_first_run(conn) is True)

        stub = StubClient()
        alert_threshold = cfg["thresholds"]["alert_threshold"]
        digest_threshold = cfg["thresholds"]["digest_threshold"]

        fresh = dedupe.filter_new(conn, items)
        check("all items new on first pass", len(fresh) == 3)

        pushes: list[tuple[str, str]] = []
        alert.send_ntfy = lambda cfg, title, message, **kw: (  # type: ignore[assignment]
            pushes.append((title, message)) or True
        )

        routed = {"alerted": 0, "held": 0, "filed": 0}
        for item in fresh:
            scored = score.score_item(stub, cfg, item)
            best = score.best_score(scored)
            lead_id = db.insert_lead(conn, item, scored, status="new")
            assert lead_id is not None
            if best >= alert_threshold:
                if alert.send_lead_alert(cfg, item, scored):
                    db.set_status(conn, lead_id, "alerted")
                    routed["alerted"] += 1
            elif best >= digest_threshold:
                routed["held"] += 1
            else:
                routed["filed"] += 1

        check("one lead alerted (88)", routed["alerted"] == 1, str(routed))
        check("one lead held for digest (71)", routed["held"] == 1, str(routed))
        check("one lead filed below threshold (2)", routed["filed"] == 1, str(routed))
        check("one ntfy push attempted", len(pushes) == 1, str(len(pushes)))
        check(
            "alert title is company + trigger",
            pushes[0][0] == "Hot Chicken Collective — expansion",
            pushes[0][0],
        )
        check(
            "alert body carries rationale and url",
            "interiors" in pushes[0][1] and "hot-chicken-second-location" in pushes[0][1],
        )

        check("3 leads stored", db.stats(conn)["leads"] == 3)
        check("no longer first run", db.is_first_run(conn) is False)

        # Second identical run must score nothing — this is the dedupe check
        # from the deploy checklist.
        calls_before = stub.calls
        second_pass = dedupe.filter_new(
            conn, ingest.fetch_all(test_cfg, max_age_days=7).items
        )
        check("second run finds zero new items", len(second_pass) == 0, str(len(second_pass)))
        check("second run makes zero api calls", stub.calls == calls_before)

        check(
            "insert of a duplicate url returns None",
            db.insert_lead(conn, items[0], score.FAILED) is None,
        )

        print("\n=== cost guard ===")
        many = [dict(items[0], url=f"https://example.com/{n}") for n in range(50)]
        capped, deferred = dedupe.apply_cost_guard(many, 40)
        check("caps at 40", len(capped) == 40, str(len(capped)))
        check("reports 10 deferred", deferred == 10, str(deferred))
        under, deferred2 = dedupe.apply_cost_guard(many[:5], 40)
        check("no capping under the limit", len(under) == 5 and deferred2 == 0)

        print("\n=== digest ===")
        leads = db.leads_for_digest(conn, hours=24, min_score=digest_threshold)
        check(
            "digest picks up the 2 qualifying leads",
            len(leads) == 2,
            f"got {len(leads)}",
        )
        check(
            "digest excludes the below-threshold lead",
            all("stormwater" not in row["title"].lower() for row in leads),
        )
        check(
            "digest is score-ordered",
            max(int(leads[0]["photo_score"]), int(leads[0]["web_score"]))
            >= max(int(leads[1]["photo_score"]), int(leads[1]["web_score"])),
        )

        local = digest.local_digest(leads)
        check("local formatter labels the alerted lead", "[ALERTED] " in local, local)
        check(
            "local formatter uses the em-dash line shape",
            local.splitlines()[0].count("—") >= 4,
            local.splitlines()[0],
        )
        check("local formatter includes links", "https://example.com" in local)

        claude_body = digest.build_digest(stub, cfg, leads)
        check("claude digest used when available", "STUB DIGEST LINE 1" in claude_body)

        class BrokenClient:
            def __init__(self) -> None:
                self.messages = self

            def create(self, **kwargs):  # noqa: ANN003
                raise RuntimeError("simulated API outage")

        fallback = digest.build_digest(BrokenClient(), cfg, leads)
        check(
            "falls back to local formatting when the api fails",
            "[ALERTED] " in fallback and "STUB" not in fallback,
        )
        check("empty lead list yields empty digest", digest.build_digest(stub, cfg, []) == "")

        title = digest.digest_title(cfg, len(leads))
        check("digest title names the count", "2 leads" in title, title)

        db.set_statuses(conn, [int(r["id"]) for r in leads], "digested")
        check(
            "digested leads are not re-sent tomorrow",
            len(db.leads_for_digest(conn, hours=24, min_score=digest_threshold)) == 0,
        )

        print("\n=== scoring failure path ===")
        odd_item = dict(items[0], url="https://example.com/unparseable", title="Mystery")
        scored = score.score_item(stub, cfg, odd_item)
        check("unparseable response scores 0", score.best_score(scored) == 0)
        check("unparseable response is recorded as failed", scored["rationale"] == "scoring failed")
        lead_id = db.insert_lead(conn, odd_item, scored)
        check("failed scoring still stores a lead", lead_id is not None)
        check("rescore finds it", len(db.failed_scorings(conn, 10)) == 1)

        class RecoveredClient(StubClient):
            def create(self, **kwargs):  # noqa: ANN003
                return StubMessage(
                    '{"company_name": "Mystery Co", "trigger_type": "launch", '
                    '"photo_score": 77, "web_score": 40, "rationale": "recovered"}'
                )

        fixed = score.score_item(RecoveredClient(), cfg, odd_item)
        db.update_scores(conn, int(lead_id), fixed)
        check("rescore updates the row", db.get_lead(conn, int(lead_id))["photo_score"] == 77)
        check("rescore clears the failure queue", len(db.failed_scorings(conn, 10)) == 0)

        print("\n=== network failure is non-fatal ===")
        offline_items, offline_ok = ingest.fetch_source(
            ingest.Source(name="dead", url="https://127.0.0.1:9/nope.xml"), cfg
        )
        check(
            "unreachable feed returns empty instead of raising",
            offline_items == [] and offline_ok is False,
        )
        missing_items, missing_ok = ingest.fetch_source(
            ingest.Source(name="missing", url=str(FIXTURE) + ".nope"), cfg
        )
        check(
            "missing local feed returns empty instead of raising",
            missing_items == [] and missing_ok is False,
        )

        dead_cfg = dict(cfg)
        dead_cfg["sources"] = {
            "google_news": {"enabled": False, "queries": []},
            "feeds": [
                {"name": "dead1", "url": "https://127.0.0.1:9/a.xml", "enabled": True},
                {"name": "dead2", "url": "https://127.0.0.1:9/b.xml", "enabled": True},
            ],
        }
        blackout = ingest.fetch_all(dead_cfg, max_age_days=7)
        check(
            "all sources failing is flagged as a blackout",
            blackout.total_blackout is True and blackout.sources_failed == 2,
        )

        mixed_cfg = dict(cfg)
        mixed_cfg["sources"] = {
            "google_news": {"enabled": False, "queries": []},
            "feeds": [
                {"name": "Fixture", "url": str(FIXTURE), "enabled": True},
                {"name": "dead", "url": "https://127.0.0.1:9/a.xml", "enabled": True},
            ],
        }
        mixed = ingest.fetch_all(mixed_cfg, max_age_days=7)
        check(
            "one dead feed among healthy ones is not a blackout",
            mixed.total_blackout is False and mixed.sources_failed == 1 and len(mixed.items) == 3,
        )

        conn.close()

    print(f"\n{'=' * 60}")
    print(f"{passed} passed, {len(failed)} failed")
    if failed:
        for name in failed:
            print(f"  FAILED: {name}")
        return 1
    print("all green")
    return 0


if __name__ == "__main__":
    sys.exit(main())
