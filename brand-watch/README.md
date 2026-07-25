# Nashville Brand Watch — v1

An always-on lead detection bot for a Nashville commercial photographer who also
builds simple brochure-style websites.

It sweeps public news sources for signals that a Nashville company is entering a
phase where brand photography or a new website becomes likely — agency account
wins, funding rounds, openings, launches, rebrands, expansions — scores each
signal with the Claude API, pushes instant alerts for hot leads, and sends one
digest each morning at 8am Central.

**It never contacts anyone.** Pitch drafting prints an email to your terminal
for you to read, edit, and send yourself. There is no code path that sends mail.

## How it works

```
                 every 3 hours, 6am–9pm Central
                              │
   ingest ──► dedupe ──► score (Claude) ──► route
  (RSS only)  (SQLite)   (1 call/item)      ├── best score ≥ 80 → instant ntfy push
                                            ├── best score 50–79 → held for the digest
                                            └── best score < 50  → stored, never surfaced

                 8:00am Central, separate timer
                              │
              last 24h of leads ≥ 50 ──► one Claude call to format ──► one ntfy push
```

`best score` is `max(photo_score, web_score)`.

## Layout

```
brand-watch/
  config.yaml                  sources, queries, thresholds, prompts — edit this, not the code
  .env                         ANTHROPIC_API_KEY, NTFY_TOPIC (never committed)
  watch/
    ingest.py                  pulls and normalizes items from all sources
    dedupe.py                  SQLite-backed seen-item tracking + cost guard
    score.py                   Claude API scoring, defensive JSON parsing
    digest.py                  builds and sends the daily digest
    alert.py                   instant ntfy pings for hot leads
    pitch.py                   outreach email drafting
    db.py                      SQLite schema + helpers
    config.py                  config/env loading
  main.py                      entry point: ingest -> dedupe -> score -> route
  digest_main.py               entry point for the 8am digest job
  tests/smoke_test.py          offline end-to-end test, no network, no API spend
  brand-watch.service|.timer
  brand-watch-digest.service|.timer
```

## Local setup

```bash
cd brand-watch
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env && chmod 600 .env    # then fill in both values
```

`NTFY_TOPIC` is your only access control on ntfy.sh — anyone who guesses the
topic name can read your leads. Use a long random string, e.g.
`openssl rand -hex 12`.

Verify nothing is broken before you spend a cent:

```bash
.venv/bin/python tests/smoke_test.py      # 67 checks, no network, no API calls
```

## Commands

| Command | What it does |
| --- | --- |
| `python main.py run` | The full sweep. What the timer runs. |
| `python main.py run --dry-run` | Shows what *would* be scored. Zero API calls, zero pushes. |
| `python main.py verify-feeds` | Checks every configured source is fetchable and parseable. |
| `python main.py test-alert` | Sends one synthetic hot lead to ntfy. Stores nothing. |
| `python main.py list` | Recent leads scoring ≥ 50. `--min-score 0` for everything. |
| `python main.py show <id>` | Every stored field for one lead. |
| `python main.py pitch <id>` | Drafts an outreach email to stdout. **Sends nothing.** |
| `python main.py status <id> <state>` | `new`, `alerted`, `digested`, `dismissed`, `contacted`. |
| `python main.py rescore` | Retries items whose scoring call errored out. |
| `python main.py stats` | Row counts. |
| `python digest_main.py` | Sends the digest. What the digest timer runs. |
| `python digest_main.py --dry-run` | Prints the digest instead of sending it. |

Flags like `--dry-run` belong to the `run` subcommand, so write
`main.py run --dry-run`. A bare `python main.py` is treated as `run`.

## Typical workflow

```bash
python main.py list                  # what came in
python main.py show 12               # read the one that looks promising
python main.py pitch 12              # get a draft, edit it, send it yourself
python main.py status 12 contacted   # so it stops showing up in digests
```

## Sources

All RSS. No headless browser, no scraping, nothing behind a paywall.

1. **Google News RSS** — one feed per query, 8 queries, all in `config.yaml`.
2. **Nashville Business Journal**, **Nashville Scene**, **Axios Nashville**.

**Verify the three direct feeds before trusting them.** Feed URLs move, and per
the v1 plan an unavailable or headline-only feed gets skipped rather than scraped
around. Run this on the droplet:

```bash
.venv/bin/python main.py verify-feeds
```

Set `enabled: false` in `config.yaml` for anything reported `FAIL`. A Google News
query returning 0 entries is normal — that query just has no recent matches.
`WARN headlines only` means the feed carries no summaries; Claude will be scoring
on the headline alone, which is weaker but still works.

## Deploying to the droplet (Ubuntu 24.04)

```bash
# 1. Dedicated unprivileged user, code at /opt/brand-watch
sudo useradd --system --home /opt/brand-watch --shell /usr/sbin/nologin brandwatch
sudo mkdir -p /opt/brand-watch
sudo rsync -a --exclude .venv --exclude data --exclude logs ./ /opt/brand-watch/
sudo mkdir -p /opt/brand-watch/data /opt/brand-watch/logs

# 2. Virtualenv
sudo python3 -m venv /opt/brand-watch/.venv
sudo /opt/brand-watch/.venv/bin/pip install -r /opt/brand-watch/requirements.txt

# 3. Secrets — root-owned, readable only by the service user
sudo cp .env /opt/brand-watch/.env
sudo chown root:brandwatch /opt/brand-watch/.env
sudo chmod 640 /opt/brand-watch/.env
sudo chown -R brandwatch:brandwatch /opt/brand-watch/data /opt/brand-watch/logs

# 4. Units
sudo cp /opt/brand-watch/brand-watch*.service /opt/brand-watch/brand-watch*.timer \
        /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now brand-watch.timer brand-watch-digest.timer

# 5. Confirm the schedule reads the way you expect
systemctl list-timers 'brand-watch*'
```

Run each job once by hand before walking away:

```bash
sudo systemctl start brand-watch.service
journalctl -u brand-watch.service -n 50 --no-pager

sudo systemctl start brand-watch-digest.service
journalctl -u brand-watch-digest.service -n 50 --no-pager
```

The timers use systemd's trailing-timezone syntax
(`OnCalendar=*-*-* 06,09,12,15,18,21:00:00 America/Chicago`), so DST is handled
for you and the droplet's own clock can stay on UTC.

## Pre-deploy checklist

| # | Check | How |
| --- | --- | --- |
| 1 | Items ingest; dedupe works on a second run | `main.py run` then `main.py run` — the second logs `0 new`, makes 0 API calls |
| 2 | A fake hot lead reaches your phone | `main.py test-alert` |
| 3 | Digest formats, and alerted leads are labelled | `digest_main.py --dry-run` — alerted leads show `[ALERTED]` |
| 4 | Network loss fails gracefully | Unplug/block the network, run `main.py run`; expect warnings per feed and no traceback |
| 5 | A day of API spend is well under $1 | Anthropic console → Usage, after 24h |

Checks 1, 3, and 4 are also covered offline by `tests/smoke_test.py`.

## Cost

`claude-sonnet-4-6` at $3 / $15 per million tokens (input / output). A scoring
call is roughly 600 input and 120 output tokens.

At the `max_items_scored_per_run: 40` cap across 6 runs a day — 240 scorings, the
absolute worst case — that's about **$0.85/day**. Real days look nothing like the
cap; a normal day scores a few dozen items total and costs a few cents. The
digest adds one call a day. If you ever want a hard ceiling, lower
`max_items_scored_per_run`.

## Failure behavior

The design assumption is that a scheduled job runs unattended, so nothing here
crashes on bad input:

- **A dead feed** is logged and skipped; the other sources still run.
- **All feeds dead** exits non-zero, so `Restart=on-failure` retries in 2 minutes
  instead of waiting 3 hours for the next cycle.
- **A malformed Claude response** stores the lead with scores of 0 and rationale
  `scoring failed`, rather than raising. `main.py rescore` retries those later.
- **A failed ntfy push on a hot lead** leaves the lead at `new`, so the 8am
  digest still surfaces it rather than the lead vanishing.
- **A failed digest formatting call** falls back to a local formatter that
  produces the same line shape.
- **A failed digest push** leaves leads un-digested so the next run retries.
- **The cost guard** defers the oldest overflow items to the next run instead of
  dropping them.

## Tuning

Everything worth changing is in `config.yaml`: the Google News queries, which
feeds are enabled, `alert_threshold` / `digest_threshold`, the cost guard, and
all three Claude prompts (scoring, digest, pitch).

Two knobs worth knowing:

- **Too many alerts?** Raise `alert_threshold` before you touch the prompt.
- **Wrong kinds of leads?** Edit `scoring.system_prompt` — add the specific thing
  you keep seeing to its "score low for" list.

## Out of scope for v1

Deliberately not built: USPTO trademark monitoring, the Nashville open data
permits/licenses feed, the website audit crawler with stock-photo detection, any
scraping of LinkedIn/Indeed/paywalled sites, any automatic email sending, and a
web dashboard.
