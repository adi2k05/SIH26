# SIH26 — AirFareX Data Pipeline & API

A cross-platform (Windows, macOS, Linux), zero-touch airfare scraping pipeline and streaming FastAPI backend built for **SIH26056 (MoSPI Real-Time Airfare Price Index — APIx)**. It collects domestic fares across 10 Indian OTAs and direct airline portals over 20 high-density DGCA corridors (`T+1`, `T+7`, `T+15`, `T+30`, `T+45`), stores them in a sharded SQLite architecture, and feeds the downstream `AirFareX` analytics dashboard.

### Live API & Developer Docs: https://airfarex-api.onrender.com/

---

## 📋 Active Sources (10 Platforms · 1,000 Daily Slots)

| Priority | Source                   | Script                       | Engine                                         |
| :------- | :----------------------- | :--------------------------- | :--------------------------------------------- |
| **P1**   | Cleartrip                | `scraper_ct.py`              | Playwright (Chrome)                            |
| **P1**   | MakeMyTrip               | `scraper_mmt.py`             | `undetected_chromedriver` (auto version-match) |
| **P1**   | Air India Direct         | `scraper_airindia_new.py`    | Patchright                                     |
| **P1**   | Air India Express Direct | `scraper_airindiaexp_new.py` | Patchright                                     |
| **P2**   | IndiGo Direct            | `scraper_indigo.py`          | Playwright (Chrome)                            |
| **P3**   | Yatra                    | `scraper_yatra.py`           | Playwright + Stealth (Chrome)                  |
| **P3**   | Ixigo                    | `scraper_ixigo.py`           | Playwright + Stealth                           |
| **P4**   | EaseMyTrip               | `scraper_emt.py`             | Playwright + Stealth                           |
| **P4**   | Goibibo                  | `scraper_goibibo.py`         | Playwright (Chrome)                            |
| **P4**   | Akasa Direct             | `scraper_akasa.py`           | Playwright (Chrome, Headless)                  |

_(Legacy/inactive: `scraper_spicejet.py`)_

---

## ✨ Key Features

- **Unified Priority-Queue Scheduler (`AUTOMATED_PIPELINE.py`):** Caps total concurrent browsers (default `3`), starts multi-cooldown sources first (P1 → P4), releases browser slots immediately during rate-limit cooldowns, and uses cooperative between-slot preemption so cooled-down P1 scrapers reclaim slots cleanly right after a SQLite commit.
- **Cross-Platform Overnight Safety:** Windows keep-awake (`SetThreadExecutionState`) and macOS keep-awake (`caffeinate`), single-instance `pipeline.lock`, daily per-source logs (`logs/YYYY-MM-DD/`), and an automatic `07:30 IST` morning cutoff for overnight runs.
- **Zero-Data-Loss DB Maintenance:** Automatic WAL-to-`DELETE` flush on exit, non-destructive B-Tree indexes, and **4-Gate Auto-Sharding** (`>= 80 MB`) with local backup, 5-metric math verification, optional Cloudflare R2 `.db.gz` cold archival, and `archive_manifest.json` tracking.
- **Strict Git Gate & Zero-Touch Publishing:** Blocks `git push` if _any_ non-`.db` file is modified/untracked, polls Render's `/api/stats` until the exact new row count is live, dispatches `AirFareX`'s `daily_pipeline.yml` GitHub Action, and sends a Telegram morning summary.
- **Low-RAM Streaming API (`api_service.py`):** Built for Render's 512 MB free tier—sequential per-shard querying (no 10-DB `ATTACH` limit), `StreamingResponse` for `/api/fares/raw`, date-range shard pruning, and live auto-refreshing stats.

---

## 📦 Installation & Setup

### Prerequisites

- Python 3.10+
- Google Chrome installed locally

### 1. Local Scraper Environment (Windows / macOS / Linux)

```bash
git clone https://github.com/adi2k05/SIH26.git
cd SIH26

pip install -r scraper-requirements.txt
playwright install chromium
patchright install chromium
```

_(Render uses the lightweight `requirements.txt` containing only `fastapi` and `uvicorn`.)_

### 2. Optional `.env` for Zero-Touch Publishing & Telegram Alerts

Create a `.env` file in the repo root (ignored by Git):

```env
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
GITHUB_PAT=
AIRFAREX_REPO=adi2k05/AirFareX
AIRFAREX_WORKFLOW=daily_pipeline.yml
AIRFAREX_REF=main
RENDER_STATS_URL=https://airfarex-api.onrender.com/api/stats

# Optional: Cloudflare R2 cold-shard offloading
R2_BUCKET=airfare-data
R2_ACCOUNT_ID=
R2_ACCESS_KEY_ID=
R2_SECRET_ACCESS_KEY=
R2_COLD_ARCHIVE_OFFLOAD=1
```

---

## 🚀 Usage

```bash
# Run full overnight priority-queue pipeline (3 max browsers, auto-publish)
python AUTOMATED_PIPELINE.py

# Check live coverage & exact missing slots from a second terminal (read-only, WAL-safe)
python AUTOMATED_PIPELINE.py --reports --missing

# Fill gaps for specific sources and auto-publish right after
python AUTOMATED_PIPELINE.py --sources mmt,ct --auto-publish

# Run only the post-scrape publish chain (WAL flush -> shard -> Git -> Render -> GH Action -> Telegram)
python AUTOMATED_PIPELINE.py --publish-only

# Verify Telegram bot credentials
python AUTOMATED_PIPELINE.py --test-telegram

# Launch local API server
uvicorn api_service:app --reload --host 0.0.0.0 --port 8000
```

---

## 📊 API Endpoints

- **`GET /api/fares/raw`**: Paginated, streamed flat fare records (`date=YYYY-MM-DD` or `hours_back=24`, `page`, `size` up to `50000`).
- **`GET /api/fares/compare`**: Lowest fare, average fare, and inventory count per OTA for a `route` and `window`.
- **`GET /api/fares/matrix`**: 2D price floor and market average grid across all 20 routes and 5 booking windows.
- **`GET /health`** / **`HEAD /health`**: Lightweight uptime check for UptimeRobot / `cron-job.org`.
- **`GET /api/stats`**: Live cached record counts (hot + cold shards) and latest IST date.
