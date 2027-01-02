# SIH26 — AirFareX Data Pipeline & API

A cross-platform (Windows, macOS, Linux), zero-touch airfare scraping pipeline and streaming FastAPI backend built for **SIH26056 (MoSPI Real-Time Airfare Price Index — APIx)**. It collects domestic fares across 10 Indian OTAs and direct airline portals over 20 high-density DGCA corridors (`T+1`, `T+7`, `T+15`, `T+30`, `T+45`), stores them in a sharded SQLite architecture, and feeds the downstream `AirFareX` analytics dashboard.

### Live API & Developer Docs: https://airfarex-api.onrender.com/

---

## 📋 Active Sources (10 Platforms · 1,000 Daily Slots)

| Priority | Source                   | Script                       | Engine                                                           |
| :------- | :----------------------- | :--------------------------- | :--------------------------------------------------------------- |
| **P1**   | Cleartrip                | `scraper_ct.py`              | Playwright (Chrome)                                              |
| **P1**   | MakeMyTrip               | `scraper_mmt.py`             | `undetected_chromedriver` (auto version-match + HTTP/2 recovery) |
| **P1**   | Air India Direct         | `scraper_airindia_new.py`    | Patchright                                                       |
| **P1**   | Air India Express Direct | `scraper_airindiaexp_new.py` | Patchright                                                       |
| **P2**   | IndiGo Direct            | `scraper_indigo.py`          | Playwright (Chrome)                                              |
| **P3**   | Yatra                    | `scraper_yatra.py`           | Playwright + Stealth (Chrome)                                    |
| **P3**   | Ixigo                    | `scraper_ixigo.py`           | Playwright + Stealth                                             |
| **P4**   | EaseMyTrip               | `scraper_emt.py`             | Playwright + Stealth                                             |
| **P4**   | Goibibo                  | `scraper_goibibo.py`         | Playwright (Chrome)                                              |
| **P4**   | Akasa Direct             | `scraper_akasa.py`           | Playwright (Chrome, Headless)                                    |

_(Legacy/inactive: `scraper_spicejet.py`)_

---

## ✨ Key Features

- **Unified Priority-Queue Scheduler (`AUTOMATED_PIPELINE.py`):** Defaults to `3` concurrent browsers (adjustable at startup via `--workers` or live while running), starts multi-cooldown sources first (P1 → P4), releases browser slots immediately during rate-limit cooldowns (including MMT's `35m → 45m → 60m` full-refill backoff and HTTP/2 block recovery), and uses cooperative between-slot preemption so cooled-down P1 scrapers reclaim slots cleanly right after a SQLite commit.
- **Live Interactive Console Controls:** Adjust worker count (`workers 5` / `workers 2`), toggle `nopush` or `dbonly` mid-run, inspect live queue `status`, or trigger graceful `stop` / DB-safe force stop `fstop` without killing committed data.
- **Cross-Platform Overnight Safety:** Windows keep-awake (`SetThreadExecutionState`), macOS keep-awake (`caffeinate`), single-instance `pipeline.lock`, daily per-source logs (`logs/YYYY-MM-DD/`), clean non-scrambled terminal routing on macOS/Linux, and an automatic `07:30 IST` morning cutoff for overnight runs (`22:00–07:29 IST`).
- **Zero-Data-Loss DB Maintenance:** Automatic WAL-to-`DELETE` flush on exit (plus `PRAGMA quick_check` integrity verification after force-stops), non-destructive B-Tree indexes, and **4-Gate Auto-Sharding** (`>= 80 MB`) with local backup, 5-metric math verification, optional Cloudflare R2 `.db.gz` cold archival, and `archive_manifest.json` tracking.
- **Strict Git Gate & Zero-Touch Publishing:** Blocks `git push` if _any_ non-`.db` file is modified/untracked, polls Render's `/api/stats` until both today's date and exact row count are live (safe for same-day gap-fill re-pushes), dispatches `AirFareX`'s `daily_pipeline.yml` GitHub Action, and sends a Telegram morning summary.
- **Low-RAM Streaming API (`api_service.py`):** Built for Render's 512 MB free tier—sequential per-shard querying (no 10-DB `ATTACH` limit), `StreamingResponse` for `/api/fares/raw`, date-range shard pruning, and live auto-refreshing stats.

---

## 📦 Installation & Setup

### Prerequisites

- Python 3.10+
- Google Chrome installed locally

### 1. Local Scraper Environment (Windows / macOS / Linux)

```bash
git clone [https://github.com/adi2k05/SIH26.git](https://github.com/adi2k05/SIH26.git)
cd SIH26

pip install -r scraper-requirements.txt
playwright install chromium
patchright install chromium
```

_(Render uses the lightweight `requirements.txt` containing only `fastapi` and `uvicorn`.)_

### 2. Optional `.env` for Zero-Touch Publishing & Telegram Alerts

Create a `.env` file in the repo root (ignored by Git):

```env
# Telegram summary alerts
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=

# Auto-trigger AirFareX GitHub Actions after Render deploys
GITHUB_PAT=
AIRFAREX_REPO=adi2k05/AirFareX
AIRFAREX_WORKFLOW=daily_pipeline.yml
AIRFAREX_REF=main
RENDER_STATS_URL=[https://airfarex-api.onrender.com/api/stats](https://airfarex-api.onrender.com/api/stats)

# Optional: Cloudflare R2 cold-shard offloading
R2_BUCKET=airfarex-artifacts
R2_ACCOUNT_ID=
R2_ACCESS_KEY_ID=
R2_SECRET_ACCESS_KEY=
R2_ENDPOINT_URL=https://<R2_ACCOUNT_ID>.r2.cloudflarestorage.com
R2_COLD_ARCHIVE_OFFLOAD=1
```

---

## 🚀 Usage

_(Use `python3` instead of `python` on macOS/Linux.)_

```bash
# Run full overnight priority-queue pipeline (default: 3 browsers, auto-publish)
python AUTOMATED_PIPELINE.py

# Increase or decrease concurrent browsers
python AUTOMATED_PIPELINE.py --workers 5

# Scrape without Git push / Render / AirFareX dispatch (keeps DB finalize + Telegram)
python AUTOMATED_PIPELINE.py --no-push

# Local SQLite DB + Telegram only (skips sharding, Git push, Render & AirFareX)
python AUTOMATED_PIPELINE.py --db-only

# Check live coverage & exact missing slots from a second terminal (read-only, WAL-safe)
python AUTOMATED_PIPELINE.py --reports --missing

# Fill gaps for specific sources and auto-publish right after
python AUTOMATED_PIPELINE.py --sources mmt,ct --auto-publish

# Run only the post-scrape publish chain (WAL flush -> shard -> Git -> Render -> GH Action -> Telegram)
python AUTOMATED_PIPELINE.py --publish-only

# Custom morning cutoff or disable cutoff completely
python AUTOMATED_PIPELINE.py --cutoff 06:45
python AUTOMATED_PIPELINE.py --no-cutoff

# macOS/Linux: print child scraper logs inline instead of only writing to logs/YYYY-MM-DD/
python3 AUTOMATED_PIPELINE.py --inline-logs

# Verify Telegram bot credentials
python AUTOMATED_PIPELINE.py --test-telegram

# Launch local API server
uvicorn api_service:app --reload --host 0.0.0.0 --port 8000
```

**Valid `--sources` aliases:** `ct`, `mmt`, `airindia` (`ai`), `airindiaexp` (`aix`), `indigo` (`6e`), `yatra`, `ixigo`, `emt`, `goibibo` (`go`), `akasa` (`qp`).

---

## 🎮 Live Console Controls (While Pipeline Is Running)

Type any command into the orchestrator terminal and press **Enter**:

| Command       | Aliases                   | Effect                                                                                                                                                      |
| :------------ | :------------------------ | :---------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `stop`        | `quit`, `exit`            | **Graceful stop:** finishes active slots, commits SQLite, flushes WAL → `DELETE`, skips push, sends Telegram.                                               |
| `fstop`       | `force stop`, `kill`      | **Force stop ASAP:** terminates active scrapers immediately; rolls back uncommitted writes & runs `PRAGMA quick_check` so prior data stays 100% safe.       |
| `workers <N>` | `worker <N>`, `w <N>`     | Changes browser concurrency live (`workers 5` launches queued scrapers; `workers 2` safely yields lowest-priority excess workers after their current slot). |
| `nopush`      | `no push`, `no-push`      | Disables Git push, Render wait, and AirFareX dispatch for the current run (keeps DB + Telegram).                                                            |
| `dbonly`      | `justdb`, `local`         | Updates local SQLite DB + Telegram only (skips sharding, Git push, Render & AirFareX).                                                                      |
| `push`        | `enable push`, `autopush` | Re-enables full auto-publish for the current run.                                                                                                           |
| `status`      | `s`                       | Prints active workers, cooldown timers, queue counts, and current publish mode.                                                                             |
| `help`        | `h`, `?`                  | Reprints the live command summary.                                                                                                                          |
| `Ctrl+C`      | —                         | **1st `Ctrl+C`** = graceful `stop`; **2nd `Ctrl+C`** = immediate `fstop`.                                                                                   |

---

## 📊 API Endpoints

- **`GET /api/fares/raw`**: Paginated, streamed flat fare records (`date=YYYY-MM-DD` or `hours_back=24`, `page`, `size` up to `50000`).
- **`GET /api/fares/compare`**: Lowest fare, average fare, and inventory count per OTA for a `route` and `window`.
- **`GET /api/fares/matrix`**: 2D price floor and market average grid across all 20 routes and 5 booking windows.
- **`GET /health`** / **`HEAD /health`**: Lightweight uptime check for UptimeRobot / `cron-job.org`.
- **`GET /api/stats`**: Live cached record counts (hot + cold shards, including integer fields for deploy verification) and latest IST date.
