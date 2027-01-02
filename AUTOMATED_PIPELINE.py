from __future__ import annotations

import argparse
import ctypes
import gzip
import json
import queue
import signal
import os
import shutil
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone

DB_PATH = "airfare_index.db"
ARCHIVE_MANIFEST_PATH = "archive_manifest.json"
LOCK_FILE_PATH = "pipeline.lock"
RUNTIME_DIR = ".pipeline_runtime"
LOGS_ROOT_DIR = "logs"
BACKUPS_DIR = "backups"

IST = timezone(timedelta(hours=5, minutes=30))
DEFAULT_WORKERS = 3
DEFAULT_MIN_COVERAGE_PCT = 85.0
SHARD_TRIGGER_MB = 80.0
MAX_GIT_DB_MB = 95.0

EXIT_OK = 0
EXIT_COOLDOWN = 42
EXIT_YIELDED = 43

TOP_20_ROUTES = [
    "DEL-BOM", "BOM-DEL", "DEL-BLR", "BLR-DEL",
    "BOM-BLR", "BLR-BOM", "DEL-HYD", "HYD-DEL",
    "DEL-CCU", "CCU-DEL", "DEL-GOI", "BOM-GOI",
    "DEL-MAA", "MAA-DEL", "BOM-MAA", "MAA-BOM",
    "BLR-HYD", "HYD-BLR", "DEL-AMD", "AMD-DEL",
]
ADVANCE_WINDOWS = [1, 7, 15, 30, 45]

# Unified Priority Registry (lower priority number = scheduled first & can preempt lower-priority workers)
SCRAPER_REGISTRY = [
    # --- P1: Slowest / Multi-Cooldown Heavyweights (start first to maximize refill cycles) ---
    {
        "script": "scraper_ct.py",
        "source": "Cleartrip",
        "priority": 1,
        "headless_only": False,
        "require_non_null": False,
        "default_cooldown_s": 150 * 60,
        "max_runs": 8,
        "aliases": ("ct", "cleartrip"),
    },
    {
        "script": "scraper_mmt.py",
        "source": "MakeMyTrip",
        "priority": 1,
        "headless_only": False,
        "require_non_null": False,
        "default_cooldown_s": 35 * 60,
        "max_runs": 10,
        "aliases": ("mmt", "makemytrip"),
    },
    {
        "script": "scraper_airindia_new.py",
        "source": "Air India Direct",
        "priority": 1,
        "headless_only": False,
        "require_non_null": False,
        "default_cooldown_s": 30 * 60,
        "max_runs": 8,
        "aliases": ("airindia", "ai", "air india", "air india direct"),
    },
    {
        "script": "scraper_airindiaexp_new.py",
        "source": "Air India Express Direct",
        "priority": 1,
        "headless_only": False,
        "require_non_null": False,
        "default_cooldown_s": 30 * 60,
        "max_runs": 8,
        "aliases": ("airindiaexp", "aix", "ix", "air india express", "air india express direct"),
    },
    # --- P2: Single 30-35m Break ---
    {
        "script": "scraper_indigo.py",
        "source": "IndiGo Direct",
        "priority": 2,
        "headless_only": False,
        "require_non_null": True,
        "default_cooldown_s": 35 * 60,
        "max_runs": 6,
        "aliases": ("indigo", "6e", "indigo direct"),
    },
    # --- P3: Slower Continuous Scrapers (chip away early during P1/P2 cooldowns so Yatra never trails alone) ---
    {
        "script": "scraper_yatra.py",
        "source": "Yatra",
        "priority": 3,
        "headless_only": False,
        "require_non_null": True,
        "default_cooldown_s": 20 * 60,
        "max_runs": 5,
        "aliases": ("yatra",),
    },
    {
        "script": "scraper_ixigo.py",
        "source": "Ixigo",
        "priority": 3,
        "headless_only": False,
        "require_non_null": False,
        "default_cooldown_s": 15 * 60,
        "max_runs": 4,
        "aliases": ("ixigo",),
    },
    # --- P4: Fast Scrapers & Short-Gap Fillers (complete quickly in <= 45m) ---
    {
        "script": "scraper_emt.py",
        "source": "EaseMyTrip",
        "priority": 4,
        "headless_only": False,
        "require_non_null": False,
        "default_cooldown_s": 10 * 60,
        "max_runs": 4,
        "aliases": ("emt", "easemytrip"),
    },
    {
        "script": "scraper_goibibo.py",
        "source": "Goibibo",
        "priority": 4,
        "headless_only": False,
        "require_non_null": False,
        "default_cooldown_s": 15 * 60,
        "max_runs": 5,
        "aliases": ("goibibo", "go"),
    },
    {
        "script": "scraper_akasa.py",
        "source": "Akasa Direct",
        "priority": 4,
        "headless_only": True,
        "require_non_null": False,
        "default_cooldown_s": 10 * 60,
        "max_runs": 4,
        "aliases": ("akasa", "qp", "akasa direct"),
    },
]

SCRAPER_BY_SCRIPT = {item["script"]: item for item in SCRAPER_REGISTRY}

_print_lock = threading.Lock()
_caffeinate_proc = None


def log(msg: str) -> None:
    with _print_lock:
        print(msg, flush=True)


def load_dotenv_file(env_path: str = ".env") -> None:
    """Zero-dependency .env loader (existing shell environment variables take precedence)."""
    if not os.path.exists(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip()
                if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
                    val = val[1:-1]
                if key:
                    os.environ.setdefault(key, val)
    except Exception as e:
        log(f"⚠️ Could not parse {env_path}: {e}")


def _get_ssl_context() -> ssl.SSLContext:
    """
    Returns an SSL context that works reliably on macOS python.org installs
    (which often lack system root certs unless certifi is supplied).
    """
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


# ---------------------------------------------------------------------------
# Cross-Platform OS Safety Helpers (Windows + macOS Keep-Awake & Lockfile)
# ---------------------------------------------------------------------------
def set_system_keep_awake(enable: bool) -> None:
    """Prevents system sleep during overnight runs on both Windows and macOS."""
    global _caffeinate_proc

    if os.name == "nt":
        try:
            ES_CONTINUOUS = 0x80000000
            ES_SYSTEM_REQUIRED = 0x00000001
            flags = (ES_CONTINUOUS | ES_SYSTEM_REQUIRED) if enable else ES_CONTINUOUS
            ctypes.windll.kernel32.SetThreadExecutionState(flags)
        except Exception:
            pass
    elif sys.platform == "darwin":
        if enable:
            if _caffeinate_proc is None or _caffeinate_proc.poll() is not None:
                try:
                    # -i prevents idle sleep; -w <pid> guarantees caffeinate exits if Python dies
                    _caffeinate_proc = subprocess.Popen(
                        ["caffeinate", "-i", "-w", str(os.getpid())],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except Exception:
                    _caffeinate_proc = None
        else:
            if _caffeinate_proc is not None:
                try:
                    _caffeinate_proc.terminate()
                    _caffeinate_proc.wait(timeout=3)
                except Exception:
                    try:
                        _caffeinate_proc.kill()
                    except Exception:
                        pass
                _caffeinate_proc = None


def _is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
                return True
            return False
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


class PipelineLock:
    """Prevents accidental duplicate pipeline runs while auto-clearing stale crash locks."""

    def __init__(self, path: str = LOCK_FILE_PATH):
        self.path = path
        self.acquired = False

    def acquire(self) -> bool:
        if os.path.exists(self.path):
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                existing_pid = int(data.get("pid", 0))
                if existing_pid and existing_pid != os.getpid() and _is_pid_running(existing_pid):
                    log(f"❌ Another pipeline instance is already running (PID {existing_pid}). Aborting.")
                    return False
                log(f"🧹 Clearing stale lockfile from exited PID {existing_pid}.")
            except Exception:
                pass
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "pid": os.getpid(),
                        "started_at_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"),
                    },
                    f,
                )
            self.acquired = True
            return True
        except Exception as e:
            log(f"⚠️ Could not create lockfile {self.path}: {e}")
            return True

    def release(self) -> None:
        if self.acquired and os.path.exists(self.path):
            try:
                os.remove(self.path)
            except Exception:
                pass
            self.acquired = False


# ---------------------------------------------------------------------------
# SQLite Helpers, Coverage Queries & B-Tree Indexing
# ---------------------------------------------------------------------------
def validate_date_str(date_str: str) -> str:
    """Validates YYYY-MM-DD format cleanly."""
    cleaned = date_str.strip()
    datetime.strptime(cleaned, "%Y-%m-%d")
    return cleaned


def _date_bounds(target_date: str) -> tuple[str, str]:
    dt = datetime.strptime(target_date, "%Y-%m-%d")
    next_date = (dt + timedelta(days=1)).strftime("%Y-%m-%d")
    return target_date, next_date


def _connect_readonly(db_path: str = DB_PATH) -> sqlite3.Connection:
    """Read-only connection safe to run alongside an active WAL scraping pipeline."""
    conn = sqlite3.connect(db_path, timeout=30)
    conn.execute("PRAGMA query_only = ON;")
    conn.execute("PRAGMA busy_timeout = 30000;")
    return conn


def enable_sqlite_wal(db_path: str = DB_PATH) -> bool:
    """Enables WAL mode ONLY for active scraping runs so parallel writers/readers don't collide."""
    try:
        with closing(sqlite3.connect(db_path, timeout=30)) as conn:
            conn.execute("PRAGMA busy_timeout = 30000;")
            mode = conn.execute("PRAGMA journal_mode=WAL;").fetchone()[0]
            return str(mode).lower() == "wal"
    except Exception as e:
        log(f"⚠️ Could not enable WAL mode: {e}")
        return False


def finalize_sqlite_for_git(db_path: str = DB_PATH, verify_integrity: bool = False) -> bool:
    """
    Flushes all WAL sidecar data back into airfare_index.db and reverts to DELETE mode
    so git push never misses freshly scraped rows and abrupt force-stops roll back
    any uncommitted in-flight writes safely while preserving all prior committed data.
    """
    if not os.path.exists(db_path):
        return True

    last_err = None
    for attempt in range(1, 5):
        try:
            with closing(sqlite3.connect(db_path, timeout=30)) as conn:
                conn.execute("PRAGMA busy_timeout = 30000;")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                mode = conn.execute("PRAGMA journal_mode=DELETE;").fetchone()[0]
                if verify_integrity:
                    chk = conn.execute("PRAGMA quick_check;").fetchone()[0]
                    if str(chk).lower() != "ok":
                        log(f"⚠️ SQLite integrity check returned: {chk}")
                    else:
                        log("🛡️ SQLite integrity verified (PRAGMA quick_check = ok) — previous data is 100% intact.")
                log(f"💾 SQLite WAL checkpointed and reverted to {str(mode).upper()} mode (git push ready).")
                return str(mode).lower() == "delete"
        except Exception as e:
            last_err = e
            if attempt < 4:
                time.sleep(1.0)
    log(f"⚠️ Could not revert WAL mode (another process may still hold the DB): {last_err}")
    return False


def ensure_performance_indexes(db_path: str = DB_PATH) -> None:
    """
    Adds non-destructive B-Tree indexes on raw_fares so Render API queries
    and local checkpoint lookups run ~10x faster without altering any row data.
    """
    if not os.path.exists(db_path):
        return
    try:
        with closing(sqlite3.connect(db_path, timeout=30)) as conn:
            conn.execute("PRAGMA busy_timeout = 30000;")
            tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='raw_fares'"
            ).fetchone()
            if not tbl:
                return
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_raw_fares_ts_fare "
                "ON raw_fares (timestamp, total_fare);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_raw_fares_route_win_src_ts "
                "ON raw_fares (route, advance_window_days, ota_source, timestamp);"
            )
            conn.commit()
            log(f"⚡ Verified B-Tree indexes on {os.path.basename(db_path)}.")
    except Exception as e:
        log(f"⚠️ Index verification warning on {db_path}: {e}")


def resolve_selected_scrapers(sources_arg: str | None) -> list[dict]:
    """Filters SCRAPER_REGISTRY using --sources (accepts aliases, source names, or script filenames)."""
    if not sources_arg:
        return list(SCRAPER_REGISTRY)

    tokens = [t.strip().lower() for t in sources_arg.split(",") if t.strip()]
    lookup: dict[str, dict] = {}
    for item in SCRAPER_REGISTRY:
        lookup[item["script"].lower()] = item
        lookup[item["script"].lower().removesuffix(".py")] = item
        lookup[item["source"].lower()] = item
        for alias in item["aliases"]:
            lookup[alias.lower()] = item

    selected = []
    seen = set()
    unknown = []
    for tok in tokens:
        match = lookup.get(tok)
        if not match:
            unknown.append(tok)
        elif match["script"] not in seen:
            seen.add(match["script"])
            selected.append(match)

    if unknown:
        valid_aliases = ", ".join(item["aliases"][0] for item in SCRAPER_REGISTRY)
        raise ValueError(
            f"Unknown source(s): {', '.join(unknown)}. Valid options: {valid_aliases}"
        )
    return selected


def get_today_ist_stats(target_date: str, source_names: list[str] | None = None):
    """Returns (record_count, last_timestamp) for target_date."""
    if not os.path.exists(DB_PATH):
        return 0, None

    start_ts, end_ts = _date_bounds(target_date)
    try:
        with closing(_connect_readonly()) as conn:
            if source_names:
                placeholders = ", ".join(["?"] * len(source_names))
                row = conn.execute(
                    f"""
                    SELECT COUNT(*), MAX(timestamp)
                    FROM raw_fares
                    WHERE timestamp >= ? AND timestamp < ?
                      AND ota_source IN ({placeholders})
                    """,
                    (start_ts, end_ts, *source_names),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT COUNT(*), MAX(timestamp)
                    FROM raw_fares
                    WHERE timestamp >= ? AND timestamp < ?
                    """,
                    (start_ts, end_ts),
                ).fetchone()
            return int(row[0] or 0), row[1]
    except Exception:
        return 0, None


def delete_date_records(target_date: str, source_names: list[str]) -> int:
    """Deletes target_date records ONLY for the selected sources (used by Overwrite mode)."""
    if not os.path.exists(DB_PATH) or not source_names:
        return 0

    start_ts, end_ts = _date_bounds(target_date)
    placeholders = ", ".join(["?"] * len(source_names))
    with closing(sqlite3.connect(DB_PATH, timeout=30)) as conn:
        conn.execute("PRAGMA busy_timeout = 30000;")
        cur = conn.execute(
            f"""
            DELETE FROM raw_fares
            WHERE timestamp >= ? AND timestamp < ?
              AND ota_source IN ({placeholders})
            """,
            (start_ts, end_ts, *source_names),
        )
        conn.commit()
        return int(cur.rowcount or 0)


def get_missing_slots(script_name: str, target_date: str) -> list[tuple[str, int]]:
    """Queries airfare_index.db and returns missing (route, window) slots for a scraper."""
    expected = [(r, w) for r in TOP_20_ROUTES for w in ADVANCE_WINDOWS]
    if not os.path.exists(DB_PATH):
        return expected

    meta = SCRAPER_BY_SCRIPT[script_name]
    source_name = meta["source"]
    require_non_null = meta["require_non_null"]
    start_ts, end_ts = _date_bounds(target_date)

    try:
        with closing(_connect_readonly()) as conn:
            non_null_sql = "AND total_fare IS NOT NULL" if require_non_null else ""
            rows = conn.execute(
                f"""
                SELECT DISTINCT route, advance_window_days
                FROM raw_fares
                WHERE ota_source = ?
                  AND timestamp >= ? AND timestamp < ?
                  {non_null_sql}
                """,
                (source_name, start_ts, end_ts),
            ).fetchall()
            present = {(r, int(w)) for r, w in rows if r is not None and w is not None}
            return [slot for slot in expected if slot not in present]
    except sqlite3.OperationalError:
        return expected


def compute_coverage_summary(
    target_date: str,
    selected_scrapers: list[dict] | None = None,
) -> dict:
    """Computes full coverage metrics used by --report, sanity gates, and Telegram notifications."""
    scrapers = selected_scrapers if selected_scrapers is not None else list(SCRAPER_REGISTRY)
    total_slots = len(TOP_20_ROUTES) * len(ADVANCE_WINDOWS)
    valid_routes = set(TOP_20_ROUTES)
    valid_windows = set(ADVANCE_WINDOWS)

    stats = {item["source"]: {"total": 0, "valid": 0, "slots": set()} for item in scrapers}
    require_map = {item["source"]: item["require_non_null"] for item in scrapers}

    if os.path.exists(DB_PATH):
        start_ts, end_ts = _date_bounds(target_date)
        try:
            with closing(_connect_readonly()) as conn:
                rows = conn.execute(
                    """
                    SELECT ota_source, route, advance_window_days,
                           COUNT(*) AS total_rows,
                           SUM(CASE WHEN total_fare IS NOT NULL THEN 1 ELSE 0 END) AS valid_rows
                    FROM raw_fares
                    WHERE timestamp >= ? AND timestamp < ?
                    GROUP BY ota_source, route, advance_window_days
                    """,
                    (start_ts, end_ts),
                ).fetchall()
            for src, route, win, total_rows, valid_rows in rows:
                if src not in stats:
                    continue
                stats[src]["total"] += int(total_rows or 0)
                stats[src]["valid"] += int(valid_rows or 0)
                if route in valid_routes and win in valid_windows:
                    if not require_map.get(src, False) or int(valid_rows or 0) > 0:
                        stats[src]["slots"].add((route, int(win)))
        except sqlite3.OperationalError:
            pass

    per_source = []
    grand_total, grand_valid, grand_slots = 0, 0, 0
    for item in scrapers:
        src = item["source"]
        d = stats[src]
        s_cnt = len(d["slots"])
        pct = (s_cnt / total_slots) * 100.0 if total_slots else 0.0
        missing = [(r, w) for r in TOP_20_ROUTES for w in ADVANCE_WINDOWS if (r, w) not in d["slots"]]
        grand_total += d["total"]
        grand_valid += d["valid"]
        grand_slots += s_cnt
        per_source.append({
            "source": src,
            "alias": item["aliases"][0],
            "total_rows": d["total"],
            "valid_rows": d["valid"],
            "slots_done": s_cnt,
            "slots_total": total_slots,
            "pct": pct,
            "missing": missing,
        })

    overall_slots = total_slots * len(scrapers)
    overall_pct = (grand_slots / overall_slots) * 100.0 if overall_slots else 0.0
    return {
        "date": target_date,
        "total_slots_per_source": total_slots,
        "overall_slots_done": grand_slots,
        "overall_slots_total": overall_slots,
        "overall_pct": overall_pct,
        "grand_total_rows": grand_total,
        "grand_valid_rows": grand_valid,
        "per_source": per_source,
    }


def print_daily_report(
    target_date: str | None = None,
    selected_scrapers: list[dict] | None = None,
    show_missing: bool = False,
) -> dict:
    report_date = target_date or datetime.now(IST).strftime("%Y-%m-%d")
    if not os.path.exists(DB_PATH):
        log(f"⚠️ Database not found: {DB_PATH}")
        return compute_coverage_summary(report_date, selected_scrapers)

    summary = compute_coverage_summary(report_date, selected_scrapers)
    total_slots = summary["total_slots_per_source"]

    log("\n" + "=" * 78)
    log(f"📊 DAILY COVERAGE REPORT | IST Date: {report_date} | Target: {total_slots} slots/source")
    log("=" * 78)
    log(f"{'Source':<26} {'Total Rows':>11} {'Valid Fares':>12} {'Slots':>10} {'Completion':>12}")
    log("-" * 78)

    for s in summary["per_source"]:
        slot_str = f"{s['slots_done']}/{s['slots_total']}"
        log(
            f"{s['source']:<26} {s['total_rows']:>11,} {s['valid_rows']:>12,} "
            f"{slot_str:>10} {s['pct']:>11.1f}%"
        )

    log("-" * 78)
    label = f"TOTAL ({len(summary['per_source'])} Active Sources)"
    total_slot_str = f"{summary['overall_slots_done']}/{summary['overall_slots_total']}"
    log(
        f"{label:<26} {summary['grand_total_rows']:>11,} {summary['grand_valid_rows']:>12,} "
        f"{total_slot_str:>10} {summary['overall_pct']:>11.1f}%"
    )
    log("=" * 78)

    if show_missing:
        log("\n📋 MISSING SLOTS BREAKDOWN:")
        log("-" * 78)
        any_missing = False
        for s in summary["per_source"]:
            missing = s["missing"]
            if not missing:
                log(f"  ✅ {s['source']}: 0 missing slots (100% complete)")
                continue

            any_missing = True
            by_route: dict[str, list[str]] = defaultdict(list)
            for r, w in missing:
                by_route[r].append(f"T+{w}")

            log(f"  ⚠️  {s['source']} ({len(missing)} missing across {len(by_route)} route(s)):")
            for r in TOP_20_ROUTES:
                if r in by_route:
                    log(f"      - {r}: {', '.join(by_route[r])}")

        if not any_missing:
            log("  🎉 Zero missing slots across all selected sources!")
        log("-" * 78)

    return summary


# ---------------------------------------------------------------------------
# 4-Gate Safe Auto-Sharding + Cloudflare R2 Cold Archival + archive_manifest.json
# ---------------------------------------------------------------------------
def _r2_client():
    bucket = os.environ.get("R2_BUCKET", "airfare-data").strip()
    account_id = os.environ.get("R2_ACCOUNT_ID", "").strip()
    access_key = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
    secret_key = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
    endpoint = os.environ.get(
        "R2_ENDPOINT_URL",
        f"https://{account_id}.r2.cloudflarestorage.com" if account_id else "",
    ).strip()
    if not all([bucket, account_id, access_key, secret_key, endpoint]):
        return None, None
    try:
        import boto3
    except ImportError:
        log("ℹ️ boto3 not installed locally; keeping archive shard locally instead of R2 cold offload.")
        return None, None
    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="auto",
    )
    return client, bucket


def _next_shard_filename(first_date: str) -> str:
    """Generates a unique archive name like 2027_01_p1_airfare_index.db without overwriting existing files."""
    ym = first_date[:7].replace("-", "_")
    manifest_names = set()
    if os.path.exists(ARCHIVE_MANIFEST_PATH):
        try:
            with open(ARCHIVE_MANIFEST_PATH, "r", encoding="utf-8") as f:
                m = json.load(f)
            for item in m.get("cold_shards", []):
                manifest_names.add(item.get("filename"))
        except Exception:
            pass

    part = 1
    while True:
        cand = f"{ym}_p{part}_airfare_index.db"
        if (
            not os.path.exists(cand)
            and cand not in manifest_names
            and not os.path.exists(os.path.join(BACKUPS_DIR, "cold_shards", cand))
        ):
            return cand
        part += 1


def _load_archive_manifest() -> dict:
    if os.path.exists(ARCHIVE_MANIFEST_PATH):
        try:
            with open(ARCHIVE_MANIFEST_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                data.setdefault("cold_shards", [])
                return data
        except Exception:
            pass
    return {"schema_version": 1, "cold_shards": []}


def _save_archive_manifest(manifest: dict) -> None:
    manifest["updated_at_ist"] = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    tmp = ARCHIVE_MANIFEST_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
    os.replace(tmp, ARCHIVE_MANIFEST_PATH)


def auto_shard_database_if_needed(
    today_ist: str,
    trigger_mb: float = SHARD_TRIGGER_MB,
    keep_recent_days: int = 2,
) -> dict:
    """
    4-Gate Zero-Data-Loss Auto-Sharding when airfare_index.db >= trigger_mb (default 80 MB):
      Gate 1: Byte-verified full local backup of untouched airfare_index.db into backups/
      Gate 2: Copy-only creation of new archive shard for older completed dates (never today_ist)
      Gate 3: 5-metric exact math verification (row count, min_ts, max_ts, sum(total_fare), non_null_count)
              + optional gzip upload to Cloudflare R2 cold storage with remote ContentLength verification
      Gate 4: Prune archived dates from airfare_index.db, VACUUM, and verify row-count conservation
    If ANY gate fails, aborts immediately leaving airfare_index.db 100% untouched.
    """
    result = {
        "sharded": False,
        "manifest_updated": False,
        "shard_name": None,
        "archived_rows": 0,
        "cold_offloaded": False,
        "note": "Under size threshold",
    }
    if not os.path.exists(DB_PATH):
        return result

    size_mb = os.path.getsize(DB_PATH) / (1024 * 1024)
    if size_mb < trigger_mb:
        result["note"] = f"Active DB is {size_mb:.1f} MB (< {trigger_mb:.0f} MB threshold)"
        return result

    log(f"\n📦 [Auto-Shard] {DB_PATH} is {size_mb:.1f} MB (>= {trigger_mb:.0f} MB). Starting 4-Gate Safe Sharding...")

    with closing(sqlite3.connect(DB_PATH, timeout=30)) as conn:
        date_rows = conn.execute(
            """
            SELECT date(timestamp) AS dt, COUNT(*)
            FROM raw_fares
            WHERE timestamp IS NOT NULL
            GROUP BY date(timestamp)
            ORDER BY dt ASC
            """
        ).fetchall()
        original_total_rows = int(conn.execute("SELECT COUNT(*) FROM raw_fares").fetchone()[0] or 0)

    distinct_dates = [r[0] for r in date_rows if r[0]]
    protected_dates = set(distinct_dates[-keep_recent_days:]) | {today_ist}
    dates_to_archive = [d for d in distinct_dates if d not in protected_dates]

    if not dates_to_archive:
        result["note"] = f"Active DB is {size_mb:.1f} MB, but too few older dates to split safely."
        log(f"ℹ️ [Auto-Shard] {result['note']}")
        return result

    # GATE 1: Full untouched local backup + size verification
    os.makedirs(BACKUPS_DIR, exist_ok=True)
    ts_tag = datetime.now(IST).strftime("%Y%m%d_%H%M%S")
    backup_path = os.path.join(BACKUPS_DIR, f"airfare_index_pre_shard_{ts_tag}.db")
    shutil.copy2(DB_PATH, backup_path)
    if os.path.getsize(backup_path) != os.path.getsize(DB_PATH):
        raise RuntimeError("Gate 1 FAILED: Local backup byte size mismatch. Aborting shard.")
    log(f"  ✅ Gate 1/4: Verified full local backup -> {backup_path}")

    # GATE 2: Copy-only archive shard creation
    shard_name = _next_shard_filename(dates_to_archive[0])
    tmp_shard_path = shard_name + ".tmp"
    if os.path.exists(tmp_shard_path):
        os.remove(tmp_shard_path)

    placeholders = ", ".join(["?"] * len(dates_to_archive))
    cols = (
        "timestamp, airline, route, advance_window_days, "
        "base_fare, taxes_fees, total_fare, ota_source, departure_time, flight_no"
    )

    try:
        with closing(sqlite3.connect(DB_PATH, timeout=30)) as src_conn, closing(
            sqlite3.connect(tmp_shard_path, timeout=30)
        ) as dst_conn:
            dst_conn.execute("""
                CREATE TABLE IF NOT EXISTS raw_fares (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp DATETIME DEFAULT (datetime('now', '+5 hours', '+30 minutes')),
                    airline TEXT, route TEXT, advance_window_days INTEGER,
                    base_fare REAL, taxes_fees REAL, total_fare REAL,
                    ota_source TEXT, departure_time TEXT, flight_no TEXT
                )
            """)
            src_cur = src_conn.execute(
                f"""
                SELECT {cols}
                FROM raw_fares
                WHERE date(timestamp) IN ({placeholders})
                ORDER BY timestamp ASC, id ASC
                """,
                dates_to_archive,
            )
            while True:
                batch = src_cur.fetchmany(10000)
                if not batch:
                    break
                dst_conn.executemany(
                    f"INSERT INTO raw_fares ({cols}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    batch,
                )
            dst_conn.commit()
            dst_conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_raw_fares_ts_fare ON raw_fares (timestamp, total_fare);"
            )
            dst_conn.commit()

        # GATE 3: 5-Metric Exact Math Verification
        verify_sql = """
            SELECT COUNT(*),
                   MIN(timestamp),
                   MAX(timestamp),
                   ROUND(COALESCE(SUM(total_fare), 0), 2),
                   COUNT(total_fare)
            FROM raw_fares
        """
        with closing(sqlite3.connect(DB_PATH, timeout=30)) as src_conn, closing(
            sqlite3.connect(tmp_shard_path, timeout=30)
        ) as dst_conn:
            src_metrics = src_conn.execute(
                f"{verify_sql} WHERE date(timestamp) IN ({placeholders})",
                dates_to_archive,
            ).fetchone()
            dst_metrics = dst_conn.execute(verify_sql).fetchone()

        if src_metrics != dst_metrics or int(dst_metrics[0] or 0) == 0:
            raise RuntimeError(
                f"Gate 3 FAILED: Verification mismatch! src={src_metrics} vs dst={dst_metrics}"
            )

        archived_rows, min_ts, max_ts, fare_sum, non_null_cnt = dst_metrics
        os.replace(tmp_shard_path, shard_name)
        log(
            f"  ✅ Gate 2 & 3/4: Verified {archived_rows:,} rows ({dates_to_archive[0]} -> {dates_to_archive[-1]}, "
            f"sum=₹{fare_sum:,.2f}) in {shard_name}."
        )

        # Optional R2 Cold Offload (keeps local backup copy in backups/cold_shards/ too!)
        cold_offloaded = False
        r2_key = None
        client, bucket = _r2_client()
        offload_enabled = os.environ.get("R2_COLD_ARCHIVE_OFFLOAD", "1").strip() == "1"
        if client is not None and bucket:
            cold_dir = os.path.join(BACKUPS_DIR, "cold_shards")
            os.makedirs(cold_dir, exist_ok=True)
            gz_local = os.path.join(cold_dir, f"{shard_name}.gz")
            with open(shard_name, "rb") as f_in, gzip.open(gz_local, "wb", compresslevel=6) as f_out:
                shutil.copyfileobj(f_in, f_out)
            local_gz_size = os.path.getsize(gz_local)
            r2_key = f"cold_shards/{shard_name}.gz"
            client.upload_file(gz_local, bucket, r2_key)
            head = client.head_object(Bucket=bucket, Key=r2_key)
            if int(head.get("ContentLength", -1)) != local_gz_size:
                raise RuntimeError("Gate 3 R2 Verification FAILED: Remote size != local compressed size.")
            log(
                f"  ☁️  Gate 3b: Verified R2 cold backup s3://{bucket}/{r2_key} "
                f"({local_gz_size / (1024 * 1024):.1f} MB compressed)."
            )
            if offload_enabled:
                shutil.move(shard_name, os.path.join(cold_dir, shard_name))
                cold_offloaded = True
                log(f"  📁 Moved local shard to {os.path.join(cold_dir, shard_name)} (Git repo stays lean).")

        # GATE 4: Prune verified dates from airfare_index.db + VACUUM + Row Conservation Check
        with closing(sqlite3.connect(DB_PATH, timeout=30)) as conn:
            conn.execute("PRAGMA busy_timeout = 30000;")
            conn.execute(
                f"DELETE FROM raw_fares WHERE date(timestamp) IN ({placeholders})",
                dates_to_archive,
            )
            conn.commit()
            remaining_rows = int(conn.execute("SELECT COUNT(*) FROM raw_fares").fetchone()[0] or 0)
            if remaining_rows + int(archived_rows) != original_total_rows:
                raise RuntimeError(
                    f"Gate 4 Conservation FAILED: {remaining_rows} + {archived_rows} != {original_total_rows}! "
                    f"Restore immediately from {backup_path}."
                )
            conn.execute("VACUUM;")
            conn.commit()

        ensure_performance_indexes(DB_PATH)
        new_size_mb = os.path.getsize(DB_PATH) / (1024 * 1024)
        log(
            f"  ✅ Gate 4/4: Pruned & VACUUMed {DB_PATH} ({size_mb:.1f} MB -> {new_size_mb:.1f} MB; "
            f"{remaining_rows:,} active + {archived_rows:,} archived = {original_total_rows:,} conserved)."
        )

        manifest_updated = False
        if cold_offloaded:
            manifest = _load_archive_manifest()
            manifest["cold_shards"].append({
                "filename": shard_name,
                "row_count": int(archived_rows),
                "non_null_fares": int(non_null_cnt),
                "min_ts": min_ts,
                "max_ts": max_ts,
                "dates": dates_to_archive,
                "r2_key": r2_key,
                "archived_at_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"),
            })
            _save_archive_manifest(manifest)
            manifest_updated = True
            log(f"  🧾 Updated {ARCHIVE_MANIFEST_PATH} with cold shard count (+{archived_rows:,}).")

        result.update({
            "sharded": True,
            "manifest_updated": manifest_updated,
            "shard_name": shard_name,
            "archived_rows": int(archived_rows),
            "cold_offloaded": cold_offloaded,
            "note": f"Archived {archived_rows:,} rows into {shard_name} ({size_mb:.1f}MB -> {new_size_mb:.1f}MB)",
        })
        return result

    except Exception:
        if os.path.exists(tmp_shard_path):
            try:
                os.remove(tmp_shard_path)
            except Exception:
                pass
        raise


# ---------------------------------------------------------------------------
# Strict Git Safety Gate, Render Polling, GitHub Actions Dispatch & Telegram
# ---------------------------------------------------------------------------
def inspect_git_working_tree(allow_manifest: bool = False) -> tuple[bool, list[str], list[str]]:
    """
    Checks `git status --porcelain` to guarantee NO file other than `.db` file(s)
    (and archive_manifest.json ONLY if sharding just updated it) is modified or untracked.
    Returns (is_safe, allowed_files, unexpected_files).
    """
    proc = subprocess.run(
        ["git", "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    )
    allowed_files: list[str] = []
    unexpected_files: list[str] = []

    for raw_line in proc.stdout.splitlines():
        if not raw_line.strip():
            continue
        path_part = raw_line[3:].strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1].strip()
        path_clean = path_part.strip('"')

        is_db = path_clean.lower().endswith(".db") and "/" not in path_clean and "\\" not in path_clean
        is_allowed_manifest = allow_manifest and path_clean == ARCHIVE_MANIFEST_PATH

        if is_db or is_allowed_manifest:
            allowed_files.append(path_clean)
        else:
            unexpected_files.append(raw_line.strip())

    return (len(unexpected_files) == 0), allowed_files, unexpected_files


def safe_git_commit_and_push(today_ist: str, summary: dict, allow_manifest: bool = False) -> tuple[bool, str]:
    """Commits and pushes ONLY after verifying no non-DB files are dirty and DB files are < 95 MB."""
    for sidecar in (f"{DB_PATH}-wal", f"{DB_PATH}-shm"):
        if os.path.exists(sidecar) and os.path.getsize(sidecar) > 0:
            return False, f"Blocked push: non-empty WAL sidecar exists ({sidecar})."

    try:
        is_safe, allowed_files, unexpected_files = inspect_git_working_tree(allow_manifest=allow_manifest)
    except Exception as e:
        return False, f"git status failed: {e}"

    if not is_safe:
        files_preview = ", ".join(unexpected_files[:8])
        if len(unexpected_files) > 8:
            files_preview += f" (+{len(unexpected_files) - 8} more)"
        return False, f"Blocked push: non-DB file(s) modified/untracked -> {files_preview}"

    if not allowed_files:
        return True, "No DB changes to commit (already up to date)."

    for fname in allowed_files:
        if os.path.exists(fname) and fname.lower().endswith(".db"):
            mb = os.path.getsize(fname) / (1024 * 1024)
            if mb >= MAX_GIT_DB_MB:
                return False, f"Blocked push: {fname} is {mb:.1f} MB (>= {MAX_GIT_DB_MB:.0f} MB GitHub safety cap)."

    commit_msg = (
        f"Daily AirfareX DB update: {today_ist} "
        f"({summary['overall_pct']:.1f}% slots | {summary['grand_valid_rows']:,} fares)"
    )

    try:
        subprocess.run(["git", "add", "--", *allowed_files], check=True, capture_output=True, text=True)
        subprocess.run(["git", "commit", "-m", commit_msg], check=True, capture_output=True, text=True)
        subprocess.run(["git", "push"], check=True, capture_output=True, text=True)
        return True, f"Pushed {', '.join(allowed_files)} successfully."
    except subprocess.CalledProcessError as e:
        err = (e.stderr or e.stdout or str(e)).strip()
        return False, f"Git commit/push failed: {err[:300]}"


def _parse_stat_int(data: dict, int_key: str, str_key: str) -> int:
    val = data.get(int_key)
    if isinstance(val, int):
        return val
    raw = str(data.get(str_key) or "").replace(",", "").replace("+", "").strip()
    return int(raw) if raw.isdigit() else 0


def poll_render_deploy(
    today_ist: str,
    expected_today_rows: int = 0,
    timeout_s: int = 420,
    poll_interval_s: int = 15,
) -> tuple[bool, str]:
    """
    Polls airfarex-api /api/stats until Render serves BOTH today's IST date AND at least
    `expected_today_rows` (handles same-day re-pushes like 90% -> 100% cleanly without
    firing GitHub Actions against the older 90% Render build).
    """
    stats_url = os.environ.get("RENDER_STATS_URL", "https://airfarex-api.onrender.com/api/stats").strip()
    target_pretty = datetime.strptime(today_ist, "%Y-%m-%d").strftime("%b %d, %Y")
    deadline = time.monotonic() + timeout_s
    ssl_ctx = _get_ssl_context()
    log(
        f"\n🌐 Waiting for Render deploy ({stats_url}) to serve {today_ist} "
        f"(>= {expected_today_rows:,} rows)..."
    )

    last_seen = "no response"
    while time.monotonic() < deadline:
        try:
            req = urllib.request.Request(stats_url, headers={"User-Agent": "AirfareX-Pipeline/2.0"})
            with urllib.request.urlopen(req, timeout=20, context=ssl_ctx) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            iso_date = str(data.get("latest_date_iso") or "").strip()
            pretty_date = str(data.get("latest_date") or "").strip()
            remote_today = _parse_stat_int(data, "today_records_int", "today_records")
            last_seen = (
                f"latest_date={pretty_date} ({iso_date or 'n/a'}), "
                f"today={remote_today:,}/{expected_today_rows:,}"
            )
            date_matches = (iso_date == today_ist) or (pretty_date == target_pretty)
            count_matches = (expected_today_rows <= 0) or (remote_today >= expected_today_rows)
            if date_matches and count_matches:
                msg = (
                    f"Render live with {today_ist} "
                    f"({remote_today:,} today / {data.get('total_records')} total)"
                )
                log(f"✅ {msg}")
                return True, msg
        except Exception as e:
            last_seen = str(e)[:120]

        time.sleep(poll_interval_s)

    return False, f"Render did not reflect {today_ist} (>= {expected_today_rows:,} rows) within {timeout_s}s (last seen: {last_seen})"


def trigger_airfarex_github_action() -> tuple[bool, str]:
    """Dispatches AirFareX's daily_pipeline.yml directly via GitHub workflow_dispatch REST API."""
    token = os.environ.get("GITHUB_PAT", "").strip()
    repo = os.environ.get("AIRFAREX_REPO", "adi2k05/AirFareX").strip()
    workflow = os.environ.get("AIRFAREX_WORKFLOW", "daily_pipeline.yml").strip()
    ref = os.environ.get("AIRFAREX_REF", "main").strip()

    if not token:
        return False, "Skipped: GITHUB_PAT not configured in .env"

    url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches"
    payload = json.dumps({"ref": ref}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "AirfareX-Pipeline/2.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20, context=_get_ssl_context()) as resp:
            if resp.status in (200, 201, 204):
                msg = f"Triggered {repo}/{workflow} on branch '{ref}' (HTTP {resp.status})"
                log(f"🚀 {msg}")
                return True, msg
            return False, f"Unexpected GitHub status HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")[:200]
        return False, f"GitHub API HTTP {e.code}: {body}"
    except Exception as e:
        return False, f"GitHub dispatch error: {e}"


def send_telegram_message(text: str) -> tuple[bool, str]:
    """Sends a formatted message to Telegram using TELEGRAM_BOT_TOKEN & TELEGRAM_CHAT_ID from .env."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return False, "Skipped: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set in .env"

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    ssl_ctx = _get_ssl_context()
    chunks = [text[i:i + 3900] for i in range(0, len(text), 3900)] or [text]
    for chunk in chunks:
        payload = json.dumps({
            "chat_id": chat_id,
            "text": chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=20, context=ssl_ctx) as resp:
                if resp.status != 200:
                    return False, f"Telegram returned HTTP {resp.status}"
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")[:200]
            return False, f"Telegram HTTP {e.code}: {body}"
        except Exception as e:
            return False, f"Telegram error: {e}"

    return True, "Telegram notification sent."


def build_telegram_summary(
    summary: dict,
    duration_min: float,
    publish_notes: list[str],
    cutoff_hit: bool = False,
    stop_reason: str | None = None,
) -> str:
    icon = "✅" if summary["overall_pct"] >= 95.0 else ("⚠️" if summary["overall_pct"] >= 80.0 else "❌")
    lines = [
        f"{icon} <b>AirFareX Pipeline Report — {summary['date']}</b>",
        f"Coverage: <b>{summary['overall_slots_done']}/{summary['overall_slots_total']} ({summary['overall_pct']:.1f}%)</b>",
        f"Valid Fares: <b>{summary['grand_valid_rows']:,}</b> | Runtime: <b>{duration_min:.1f} min</b>",
    ]
    if stop_reason:
        lines.append(f"🛑 <i>{stop_reason}</i>")
    elif cutoff_hit:
        lines.append("⏰ <i>Stopped cleanly at morning cutoff window.</i>")

    lines.append("\n<pre>")
    lines.append(f"{'Source':<15} {'Slots':>7} {'Pct':>6}")
    lines.append("-" * 30)
    for s in summary["per_source"]:
        short = s["source"].replace(" Direct", "")[:15]
        lines.append(f"{short:<15} {s['slots_done']:>3}/{s['slots_total']:<3} {s['pct']:>5.1f}%")
    lines.append("</pre>")

    incomplete = [s for s in summary["per_source"] if s["missing"]]
    if incomplete:
        lines.append("<b>Remaining Gaps:</b>")
        for s in incomplete:
            lines.append(f"• {s['source']}: {len(s['missing'])} slot(s) missing")

    if publish_notes:
        lines.append("\n<b>Publish Pipeline:</b>")
        for note in publish_notes:
            lines.append(f"• {note}")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Unified Priority-Queue Cooperative Scheduler
# ---------------------------------------------------------------------------
def compute_cutoff_datetime(cutoff_arg: str | None, no_cutoff: bool) -> datetime | None:
    """
    Determines the overnight morning cutoff in IST:
    - If --no-cutoff: returns None.
    - If --cutoff HH:MM is explicitly given: schedules next occurrence of HH:MM IST.
    - Otherwise (default): applies 07:30 IST automatically for overnight runs (22:00-07:29 IST),
      and disables cutoff for daytime manual reruns (07:30-21:59 IST).
    """
    if no_cutoff:
        return None
    now = datetime.now(IST)
    if cutoff_arg:
        hh, mm = map(int, cutoff_arg.strip().split(":"))
        target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return target

    if now.hour >= 22:
        return (now + timedelta(days=1)).replace(hour=7, minute=30, second=0, microsecond=0)
    if now.hour < 7 or (now.hour == 7 and now.minute < 30):
        return now.replace(hour=7, minute=30, second=0, microsecond=0)
    return None


def _read_and_clear_status_file(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        data = {}
    try:
        os.remove(path)
    except Exception:
        pass
    return data if isinstance(data, dict) else {}


def _remove_file_quietly(path: str) -> None:
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


def _print_live_controls(max_workers: int, skip_git_push: bool, db_only: bool) -> None:
    mode_label = "DB-ONLY (no shard / no push)" if db_only else ("NO-PUSH (local DB + Telegram)" if skip_git_push else "FULL AUTO-PUBLISH")
    log("-" * 74)
    log("🎮 LIVE CONTROLS (type command + Enter anytime | Ctrl+C = graceful stop, 2nd Ctrl+C = force stop):")
    log("   • stop              : Graceful stop (finishes current slot, commits DB, skips push)")
    log("   • fstop             : Force stop ASAP (terminates active scrapers; previous DB data stays 100% safe)")
    log("   • workers <N>       : Change max browsers live (e.g. 'workers 5' up, 'workers 2' safe decrease)")
    log("   • nopush            : Skip Git push, Render wait & AirFareX dispatch (keeps DB + Telegram)")
    log("   • dbonly            : Only update local DB + Telegram (skips sharding, Git push & Render)")
    log("   • push              : Re-enable full auto-publish")
    log("   • status  |  help   : Show live worker/queue status or reprint this command list")
    log(f"   Active Settings     : workers={max_workers} | publish={mode_label}")
    log("-" * 74)


def _force_kill_process_tree(proc: subprocess.Popen, label: str = "scraper") -> None:
    """Terminates a child scraper and its browser process tree cleanly on Windows & macOS/Linux."""
    if proc is None or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            proc.terminate()
        else:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except Exception:
                proc.terminate()
    except Exception:
        pass

    deadline = time.monotonic() + 2.0
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.15)

    if proc.poll() is None:
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                )
            else:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    proc.kill()
        except Exception as e:
            log(f"⚠️ Force-kill warning for {label} (PID {proc.pid}): {e}")
        try:
            proc.wait(timeout=3.0)
        except Exception:
            pass


def _start_console_command_listener(cmd_queue: "queue.Queue[str]", stop_event: threading.Event) -> None:
    """
    Daemon thread reading live commands from stdin without blocking shutdown.
    Only activates when stdin is an interactive TTY (safe for cron/Task Scheduler).
    """
    try:
        if sys.stdin is None or sys.stdin.closed or not sys.stdin.isatty():
            return
    except Exception:
        return

    def _reader():
        while not stop_event.is_set():
            try:
                line = sys.stdin.readline()
            except Exception:
                break
            if not line:
                break
            cmd = line.strip()
            if cmd:
                cmd_queue.put(cmd)

    threading.Thread(target=_reader, name="live-cmd-reader", daemon=True).start()


def run_priority_scheduler(
    selected_scrapers: list[dict],
    max_workers: int,
    today_ist: str,
    mode: str,
    initial_force_rescrape: bool,
    cutoff_dt: datetime | None,
    inline_logs: bool = False,
    initial_skip_git_push: bool = False,
    initial_db_only: bool = False,
    cmd_queue: "queue.Queue[str] | None" = None,
) -> dict:
    """
    Unified Priority-Queue Scheduler with Cooperative Yielding & Live Console Controls:
      - At most `current_max_workers` browsers run concurrently across ALL selected scrapers.
      - Live commands: stop, fstop, workers <N>, nopush, dbonly (justdb), push, status, help.
      - 1st Ctrl+C = graceful stop; 2nd Ctrl+C = immediate force stop (DB-safe).
      - On macOS/Linux, children start in their own session (start_new_session=True) so
        Ctrl+C in the orchestrator triggers graceful between-slot shutdown cleanly.
    """
    os.makedirs(RUNTIME_DIR, exist_ok=True)
    log_dir = os.path.join(LOGS_ROOT_DIR, today_ist)
    os.makedirs(log_dir, exist_ok=True)

    if os.name != "nt" and not inline_logs:
        log(f"📝 [macOS/Linux] Child scraper logs are routed cleanly to {log_dir}/<source>.log (use --inline-logs to print inline).")

    current_max_workers = max(1, int(max_workers))
    skip_git_push = bool(initial_skip_git_push)
    db_only = bool(initial_db_only)
    if db_only:
        skip_git_push = True

    tasks: dict[str, dict] = {}
    for item in selected_scrapers:
        script = item["script"]
        if not os.path.exists(script):
            log(f"⚠️  Skipping {script}: script file not found.")
            continue

        alias = item["aliases"][0]
        missing_cnt = len(get_missing_slots(script, today_ist))
        if not initial_force_rescrape and missing_cnt == 0:
            log(f"⏩ [Scheduler] {item['source']} already at 100/100 slots — marked DONE.")
            init_state = "DONE"
        else:
            init_state = "READY"

        tasks[script] = {
            "meta": item,
            "alias": alias,
            "state": init_state,
            "ready_at": 0.0,
            "runs": 0,
            "max_runs": 1 if mode == "r" else item["max_runs"],
            "cooldown_step": 0,
            "no_progress_streak": 0,
            "force_next": initial_force_rescrape,
            "missing_before": missing_cnt,
            "yield_file": os.path.abspath(os.path.join(RUNTIME_DIR, f"yield_{alias}.flag")),
            "status_file": os.path.abspath(os.path.join(RUNTIME_DIR, f"status_{alias}.json")),
            "log_file": os.path.abspath(os.path.join(log_dir, f"{alias}.log")),
        }
        _remove_file_quietly(tasks[script]["yield_file"])
        _remove_file_quietly(tasks[script]["status_file"])

    running: dict[str, dict] = {}
    cutoff_hit = False
    stop_mode: str | None = None      # None | "graceful" | "force"
    stop_reason: str | None = None

    listener_stop = threading.Event()
    if cmd_queue is None:
        cmd_queue = queue.Queue()
        _start_console_command_listener(cmd_queue, listener_stop)

    _print_live_controls(current_max_workers, skip_git_push, db_only)

    def _close_child_log(info: dict) -> None:
        fh = info.get("log_fh")
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass
            info["log_fh"] = None

    def _signal_yield(script: str) -> None:
        info = running.get(script)
        if not info or info["yield_sent"]:
            return
        try:
            open(tasks[script]["yield_file"], "w").close()
            info["yield_sent"] = True
        except Exception:
            pass

    def _request_graceful_stop(reason_msg: str) -> None:
        nonlocal stop_mode, stop_reason
        if stop_mode is None:
            stop_mode = "graceful"
            stop_reason = reason_msg
            log(
                f"\n🛑 {reason_msg}\n"
                "   Signaling active scrapers to finish their current slot & commit safely to SQLite...\n"
                "   (Tip: type 'fstop' or press Ctrl+C again to force-stop immediately.)"
            )
            for sc in list(running.keys()):
                _signal_yield(sc)

    def _execute_force_stop(reason_msg: str) -> None:
        nonlocal stop_mode, stop_reason
        stop_mode = "force"
        stop_reason = reason_msg
        log(f"\n⚡ {reason_msg}")
        log("   Terminating active scrapers immediately (previous days & committed rows stay 100% safe)...")
        for sc in list(running.keys()):
            info = running.pop(sc)
            _force_kill_process_tree(info["proc"], label=tasks[sc]["meta"]["source"])
            _close_child_log(info)
            _remove_file_quietly(tasks[sc]["yield_file"])
            _remove_file_quietly(tasks[sc]["status_file"])

    def _print_live_status() -> None:
        mode_lbl = "DB-ONLY" if db_only else ("NO-PUSH" if skip_git_push else "FULL AUTO-PUBLISH")
        done_cnt = sum(1 for t in tasks.values() if t["state"] == "DONE")
        ready_cnt = sum(1 for t in tasks.values() if t["state"] == "READY")
        cd_items = [(t["meta"]["source"], max(0, int(t["ready_at"] - time.monotonic()))) for t in tasks.values() if t["state"] == "COOLDOWN"]
        active_names = [
            f"{tasks[s]['meta']['source']}(P{tasks[s]['meta']['priority']}{', yielding' if info['yield_sent'] else ''})"
            for s, info in running.items()
        ]
        log("-" * 74)
        log(
            f"📌 LIVE STATUS | Workers: {len(running)}/{current_max_workers} | "
            f"Done: {done_cnt}/{len(tasks)} | Ready: {ready_cnt} | Cooldown: {len(cd_items)} | Publish: {mode_lbl}"
        )
        log(f"   Running  : {', '.join(active_names) if active_names else 'None'}")
        if cd_items:
            cd_str = ", ".join(f"{name} ({sec // 60}m{sec % 60:02d}s)" for name, sec in sorted(cd_items, key=lambda x: x[1]))
            log(f"   Cooldown : {cd_str}")
        if stop_mode:
            log(f"   Stopping : {stop_mode.upper()} ({stop_reason})")
        log("-" * 74)

    def _process_live_commands() -> None:
        nonlocal current_max_workers, skip_git_push, db_only
        while True:
            try:
                raw_cmd = cmd_queue.get_nowait()
            except queue.Empty:
                break

            cmd_norm = " ".join(raw_cmd.strip().lower().split())
            if not cmd_norm:
                continue

            if cmd_norm in ("stop", "quit", "exit"):
                _request_graceful_stop("Graceful stop requested via console ('stop').")
                continue

            if cmd_norm in ("fstop", "force stop", "forcestop", "kill"):
                _execute_force_stop("Force stop requested via console ('fstop').")
                return

            if cmd_norm in ("nopush", "no push", "no-push"):
                skip_git_push = True
                log("🚫 [Live Control] Auto-push DISABLED for this run (will still finalize DB + send Telegram).")
                continue

            if cmd_norm in ("dbonly", "db only", "db-only", "justdb", "just db", "local"):
                db_only = True
                skip_git_push = True
                log("💾 [Live Control] DB-ONLY mode enabled (skips sharding, Git push, Render & AirFareX; keeps local DB + Telegram).")
                continue

            if cmd_norm in ("push", "enable push", "autopush"):
                db_only = False
                skip_git_push = False
                log("🚀 [Live Control] Full auto-publish RE-ENABLED for this run.")
                continue

            if cmd_norm in ("status", "s"):
                _print_live_status()
                continue

            if cmd_norm in ("help", "h", "?"):
                _print_live_controls(current_max_workers, skip_git_push, db_only)
                continue

            parts = cmd_norm.split()
            if parts[0] in ("worker", "workers", "w") and len(parts) == 2 and parts[1].isdigit():
                new_val = int(parts[1])
                if new_val < 1:
                    log("⚠️ [Live Control] Workers must be >= 1. Use 'stop' to stop the pipeline.")
                    continue
                old_val = current_max_workers
                current_max_workers = new_val
                if new_val > old_val:
                    log(f"⬆️  [Live Control] Increased max workers: {old_val} -> {new_val} (launching queued scrapers if ready).")
                elif new_val < old_val:
                    active_not_yielding = [s for s, info in running.items() if not info["yield_sent"]]
                    excess = len(active_not_yielding) - new_val
                    log(f"⬇️  [Live Control] Reduced max workers: {old_val} -> {new_val}.")
                    if excess > 0:
                        victims = sorted(
                            active_not_yielding,
                            key=lambda s: (tasks[s]["meta"]["priority"], running[s]["started_at"]),
                            reverse=True,
                        )[:excess]
                        for v in victims:
                            _signal_yield(v)
                            log(
                                f"   🤝 Signaling {tasks[v]['meta']['source']} (P{tasks[v]['meta']['priority']}) "
                                "to yield safely after its current slot."
                            )
                else:
                    log(f"ℹ️  [Live Control] Max workers is already {new_val}.")
                continue

            log(f"❓ Unknown command '{raw_cmd}'. Type 'help' to see live commands.")

    def _launch_task(script: str) -> None:
        t = tasks[script]
        meta = t["meta"]
        _remove_file_quietly(t["yield_file"])
        _remove_file_quietly(t["status_file"])

        t["missing_before"] = len(get_missing_slots(script, today_ist))
        if not t["force_next"] and t["missing_before"] == 0:
            t["state"] = "DONE"
            return

        env = os.environ.copy()
        env["ORCHESTRATOR_MANAGED"] = "1"
        env["TARGET_DATE_IST"] = today_ist
        env["FORCE_RESCRAPE"] = "1" if t["force_next"] else "0"
        env["HEADLESS_MODE"] = "1" if meta["headless_only"] else "0"
        env["PYTHONUNBUFFERED"] = "1"
        env["YIELD_SIGNAL_FILE"] = t["yield_file"]
        env["PIPELINE_STATUS_FILE"] = t["status_file"]
        env["SCRAPER_COOLDOWN_STEP"] = str(t["cooldown_step"])

        t["force_next"] = False
        log_fh = None
        popen_kwargs: dict = {"env": env}

        if os.name == "nt":
            env["PIPELINE_LOG_FILE"] = t["log_file"]
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_CONSOLE
        elif inline_logs:
            env["PIPELINE_LOG_FILE"] = t["log_file"]
            popen_kwargs["start_new_session"] = True
        else:
            env.pop("PIPELINE_LOG_FILE", None)
            log_fh = open(t["log_file"], "a", encoding="utf-8", buffering=1)
            popen_kwargs["stdout"] = log_fh
            popen_kwargs["stderr"] = subprocess.STDOUT
            popen_kwargs["start_new_session"] = True

        try:
            proc = subprocess.Popen([sys.executable, script], **popen_kwargs)
        except Exception as e:
            if log_fh is not None:
                try:
                    log_fh.close()
                except Exception:
                    pass
            log(f"❌ Failed to launch {script}: {e}")
            t["runs"] += 1
            t["state"] = "EXHAUSTED" if t["runs"] >= t["max_runs"] else "COOLDOWN"
            t["ready_at"] = time.monotonic() + 60.0
            return

        t["state"] = "RUNNING"
        running[script] = {
            "proc": proc,
            "started_at": time.monotonic(),
            "yield_sent": False,
            "log_fh": log_fh,
        }
        log(
            f"🚀 [Slot {len(running)}/{current_max_workers}] Launched {meta['source']} "
            f"(P{meta['priority']} | {t['missing_before']} missing | run {t['runs'] + 1}/{t['max_runs']})"
        )

    def _handle_finished(script: str, returncode: int) -> None:
        t = tasks[script]
        meta = t["meta"]
        _remove_file_quietly(t["yield_file"])
        status = _read_and_clear_status_file(t["status_file"])
        missing_after = len(get_missing_slots(script, today_ist))
        gained = max(0, t["missing_before"] - missing_after)

        if missing_after == 0:
            t["state"] = "DONE"
            log(f"🎯 [DONE] {meta['source']} reached 100/100 slots! (+{gained} this pass)")
            return

        if returncode == EXIT_YIELDED or status.get("state") == "YIELDED":
            t["state"] = "READY"
            t["ready_at"] = 0.0
            if gained > 0:
                t["no_progress_streak"] = 0
                t["cooldown_step"] = 0
            log(
                f"🤝 [YIELDED] {meta['source']} yielded cleanly (+{gained} slots, {missing_after} left). "
                f"Re-queued as READY."
            )
            return

        t["runs"] += 1
        if gained > 0:
            t["no_progress_streak"] = 0
        else:
            t["no_progress_streak"] += 1

        if t["runs"] >= t["max_runs"]:
            t["state"] = "EXHAUSTED"
            log(f"🏁 [MAX RUNS] {meta['source']} reached {t['runs']}/{t['max_runs']} passes ({missing_after} left).")
            return

        if returncode == EXIT_COOLDOWN or status.get("state") == "COOLDOWN":
            cd_sec = int(status.get("cooldown_seconds") or meta["default_cooldown_s"])
            if gained > 0:
                t["cooldown_step"] = 0
            else:
                t["cooldown_step"] += 1
            t["state"] = "COOLDOWN"
            t["ready_at"] = time.monotonic() + cd_sec
            resume_ist = (datetime.now(IST) + timedelta(seconds=cd_sec)).strftime("%H:%M:%S IST")
            reason = status.get("reason") or "Rate-limit cooldown"
            log(
                f"⏳ [COOLDOWN] {meta['source']} (+{gained} slots, {missing_after} left) -> "
                f"resting {cd_sec // 60}m until {resume_ist} ({reason})"
            )
            return

        if t["no_progress_streak"] >= 2:
            t["state"] = "EXHAUSTED"
            log(
                f"⚠️  [STOPPED] {meta['source']} made 0 progress across {t['no_progress_streak']} consecutive passes "
                f"({missing_after} left)."
            )
            return

        retry_cd = 10 * 60 if gained == 0 else 60
        t["state"] = "COOLDOWN"
        t["ready_at"] = time.monotonic() + retry_cd
        resume_ist = (datetime.now(IST) + timedelta(seconds=retry_cd)).strftime("%H:%M:%S IST")
        log(
            f"🔄 [GAP RETRY] {meta['source']} finished pass (+{gained} slots, {missing_after} left) -> "
            f"retrying at {resume_ist}."
        )

    try:
        while True:
            try:
                now_mono = time.monotonic()
                now_ist = datetime.now(IST)

                # 0. Process any typed live console commands immediately
                _process_live_commands()
                if stop_mode == "force":
                    break

                # 1. Harvest finished worker processes
                for script in list(running.keys()):
                    rc = running[script]["proc"].poll()
                    if rc is not None:
                        info = running.pop(script)
                        _close_child_log(info)
                        _handle_finished(script, rc)

                # 2a. Manual graceful stop: wait for signaled scrapers to exit cleanly
                if stop_mode == "graceful":
                    if not running:
                        break
                    time.sleep(0.5)
                    continue

                # 2b. Check morning cutoff (request graceful yield from active workers)
                if cutoff_dt is not None and now_ist >= cutoff_dt:
                    if not cutoff_hit:
                        cutoff_hit = True
                        log(
                            f"\n⏰ Morning cutoff reached ({cutoff_dt.strftime('%H:%M IST')}). "
                            f"Requesting graceful between-slot yield from active scrapers..."
                        )
                        for script in list(running.keys()):
                            _signal_yield(script)
                    if not running:
                        break
                    time.sleep(1.0)
                    continue

                # 3. Promote expired COOLDOWN tasks back to READY
                for script, t in tasks.items():
                    if t["state"] == "COOLDOWN" and now_mono >= t["ready_at"]:
                        if len(get_missing_slots(script, today_ist)) == 0:
                            t["state"] = "DONE"
                        else:
                            t["state"] = "READY"
                            log(f"🔔 [READY] {t['meta']['source']} cooldown complete — re-entering priority queue.")

                # 4. Build sorted READY queue: (priority ASC, missing_slots DESC, runs ASC)
                ready_scripts = [s for s, t in tasks.items() if t["state"] == "READY"]
                ready_scripts.sort(
                    key=lambda s: (
                        tasks[s]["meta"]["priority"],
                        -len(get_missing_slots(s, today_ist)),
                        tasks[s]["runs"],
                    )
                )

                # 5. Fill available browser slots
                while len(running) < current_max_workers and ready_scripts:
                    next_script = ready_scripts.pop(0)
                    _launch_task(next_script)

                # 6. Cooperative Preemption
                if ready_scripts and len(running) >= current_max_workers:
                    top_waiting_prio = tasks[ready_scripts[0]]["meta"]["priority"]
                    preemptable = [
                        s
                        for s, info in running.items()
                        if tasks[s]["meta"]["priority"] > top_waiting_prio and not info["yield_sent"]
                    ]
                    if preemptable:
                        victim = max(
                            preemptable,
                            key=lambda s: (tasks[s]["meta"]["priority"], running[s]["started_at"]),
                        )
                        _signal_yield(victim)
                        log(
                            f"🤝 [PREEMPT] {tasks[ready_scripts[0]]['meta']['source']} (P{top_waiting_prio}) is ready! "
                            f"Signaling {tasks[victim]['meta']['source']} (P{tasks[victim]['meta']['priority']}) to yield after current slot."
                        )

                # 7. Check termination
                remaining_active = [
                    s for s, t in tasks.items() if t["state"] in ("READY", "RUNNING", "COOLDOWN")
                ]
                if not remaining_active and not running:
                    break

                time.sleep(0.5 if not cmd_queue.empty() else 1.0)

            except KeyboardInterrupt:
                if stop_mode is None:
                    _request_graceful_stop("Ctrl+C received — initiating graceful stop.")
                else:
                    _execute_force_stop("Second Ctrl+C received — escalating to immediate force stop (fstop).")
                    break
    finally:
        listener_stop.set()
        for script in list(running.keys()):
            _close_child_log(running[script])
        for t in tasks.values():
            _remove_file_quietly(t["yield_file"])
            _remove_file_quietly(t["status_file"])

    return {
        "cutoff_hit": cutoff_hit,
        "stop_mode": stop_mode,
        "stop_reason": stop_reason,
        "skip_git_push": skip_git_push or (stop_mode is not None),
        "db_only": db_only or (stop_mode is not None),
        "final_workers": current_max_workers,
    }


# ---------------------------------------------------------------------------
# Post-Scrape Zero-Touch Publish Pipeline
# ---------------------------------------------------------------------------
def run_publish_pipeline(
    today_ist: str,
    summary: dict,
    min_coverage_pct: float,
    skip_git_push: bool = False,
    db_only: bool = False,
    verify_db_integrity: bool = False,
) -> list[str]:
    notes: list[str] = []

    wal_ok = finalize_sqlite_for_git(DB_PATH, verify_integrity=verify_db_integrity)
    notes.append("SQLite WAL flushed -> DELETE" if wal_ok else "SQLite WAL revert warning")
    ensure_performance_indexes(DB_PATH)

    if db_only:
        notes.append("DB-only mode: skipped auto-sharding, Git push, Render wait & AirFareX dispatch")
        return notes

    if summary["overall_pct"] < min_coverage_pct:
        msg = (
            f"Auto-publish skipped: coverage {summary['overall_pct']:.1f}% < "
            f"{min_coverage_pct:.1f}% safety threshold."
        )
        log(f"⚠️ {msg}")
        notes.append(msg)
        return notes

    manifest_updated = False
    try:
        shard_res = auto_shard_database_if_needed(today_ist)
        notes.append(f"Auto-shard: {shard_res['note']}")
        manifest_updated = bool(shard_res.get("manifest_updated"))
    except Exception as e:
        msg = f"Auto-shard aborted safely (active DB untouched): {e}"
        log(f"❌ {msg}")
        notes.append(msg)
        return notes

    if skip_git_push:
        notes.append("Git push, Render wait & AirFareX dispatch skipped (no-push mode)")
        return notes

    pushed, git_msg = safe_git_commit_and_push(today_ist, summary, allow_manifest=manifest_updated)
    log(f"{'✅' if pushed else '🛑'} [Git] {git_msg}")
    notes.append(f"Git: {git_msg}")
    if not pushed:
        return notes

    expected_today_rows, _ = get_today_ist_stats(today_ist)
    render_ok, render_msg = poll_render_deploy(today_ist, expected_today_rows=expected_today_rows)
    notes.append(f"Render: {render_msg}")
    if not render_ok:
        log(f"⚠️ {render_msg} (Skipping GitHub Actions dispatch until Render updates.)")
        return notes

    gh_ok, gh_msg = trigger_airfarex_github_action()
    notes.append(f"GitHub Actions: {gh_msg}")
    return notes


# ---------------------------------------------------------------------------
# Main Entrypoint
# ---------------------------------------------------------------------------
def run_pipeline() -> None:
    load_dotenv_file(".env")

    parser = argparse.ArgumentParser(description="AirFareX Unified Priority-Queue Overnight Pipeline")
    parser.add_argument(
        "--worker", "--workers",
        dest="workers",
        type=int,
        default=DEFAULT_WORKERS,
        help=f"Max concurrent browsers TOTAL across all scrapers (default: {DEFAULT_WORKERS})",
    )
    parser.add_argument(
        "--report", "--reports",
        dest="report",
        action="store_true",
        help="Show daily coverage report and exit",
    )
    parser.add_argument(
        "--missing",
        action="store_true",
        help="Show exact missing slots per source (implies --report) and exit",
    )
    parser.add_argument(
        "--source", "--sources",
        dest="sources",
        type=str,
        default=None,
        help="Comma-separated sources (e.g. --sources ct,mmt,airindia)",
    )
    parser.add_argument("--date", type=str, default=None, help="Target date YYYY-MM-DD for --report/--missing")
    parser.add_argument("--cutoff", type=str, default=None, help="Morning stop time in IST (HH:MM, e.g. 07:30)")
    parser.add_argument("--no-cutoff", action="store_true", help="Disable automatic 07:30 IST overnight cutoff")
    parser.add_argument(
        "--inline-logs",
        action="store_true",
        help="On macOS/Linux, print child scraper logs inline in the main terminal instead of routing only to logs/",
    )
    parser.add_argument(
        "--no-auto-publish", "--no-push",
        dest="no_auto_publish",
        action="store_true",
        help="Scrape + WAL flush + B-Tree index + Telegram only; skip Git push, Render poll, and GitHub Actions dispatch",
    )
    parser.add_argument(
        "--db-only", "--just-db",
        dest="db_only",
        action="store_true",
        help="Update local SQLite DB + Telegram only (skips auto-sharding, Git push, Render poll & GitHub Actions)",
    )
    parser.add_argument(
        "--auto-publish",
        action="store_true",
        help="Force auto-publish even when running a --sources subset (great for manual gap-fill runs)",
    )
    parser.add_argument(
        "--publish-only",
        action="store_true",
        help="Skip scraping and run post-scrape publish pipeline (WAL flush -> shard -> Git -> Render -> GH Action -> Telegram)",
    )
    parser.add_argument(
        "--min-coverage",
        type=float,
        default=DEFAULT_MIN_COVERAGE_PCT,
        help=f"Minimum overall completion %% required for auto-publish (default: {DEFAULT_MIN_COVERAGE_PCT})",
    )
    parser.add_argument("--test-telegram", action="store_true", help="Send a test Telegram message and exit")
    args = parser.parse_args()

    if args.test_telegram:
        ok, msg = send_telegram_message(
            f"✈️ <b>AirFareX Pipeline Test</b>\nTelegram alerts are active!\n"
            f"Time: {datetime.now(IST).strftime('%Y-%m-%d %H:%M:%S IST')}"
        )
        log(f"{'✅' if ok else '❌'} {msg}")
        return

    if args.date:
        try:
            args.date = validate_date_str(args.date)
        except ValueError:
            log(f"❌ Invalid --date '{args.date}'. Expected YYYY-MM-DD (e.g., 2027-01-02).")
            return

    try:
        selected_scrapers = resolve_selected_scrapers(args.sources)
    except ValueError as e:
        log(f"❌ {e}")
        return

    # Read-only monitoring mode (NEVER touches WAL or lockfile)
    if args.report or args.missing:
        print_daily_report(
            target_date=args.date,
            selected_scrapers=selected_scrapers,
            show_missing=args.missing,
        )
        return

    today_ist = args.date or datetime.now(IST).strftime("%Y-%m-%d")

    if args.publish_only:
        full_summary = print_daily_report(today_ist, selected_scrapers=None, show_missing=True)
        notes = run_publish_pipeline(
            today_ist=today_ist,
            summary=full_summary,
            min_coverage_pct=args.min_coverage,
            skip_git_push=args.no_auto_publish or args.db_only,
            db_only=args.db_only,
        )
        tg_ok, tg_msg = send_telegram_message(build_telegram_summary(full_summary, 0.0, notes))
        log(f"{'📲' if tg_ok else 'ℹ️'} {tg_msg}")
        return

    lock = PipelineLock(LOCK_FILE_PATH)
    if not lock.acquire():
        return

    start_mono = time.monotonic()
    max_workers = max(1, args.workers)
    selected_source_names = [item["source"] for item in selected_scrapers]
    today_count, last_ts = get_today_ist_stats(today_ist, selected_source_names)
    try:
        cutoff_dt = compute_cutoff_datetime(args.cutoff, args.no_cutoff)
    except ValueError:
        log(f"❌ Invalid --cutoff '{args.cutoff}'. Expected HH:MM in 24-hour IST (e.g., 07:30).")
        lock.release()
        return

    log("=" * 74)
    log(f"✈️  AirFareX Unified Priority Pipeline ({max_workers} Browsers Max) | {today_ist}")
    if cutoff_dt:
        log(f"⏰ Morning cutoff active: {cutoff_dt.strftime('%Y-%m-%d %H:%M IST')}")
    if args.sources:
        log(f"🎯 Selected Sources ({len(selected_scrapers)}): {', '.join(selected_source_names)}")
    log("=" * 74)

    mode = "fresh"
    force_rescrape = False
    finalized_in_publish = False

    try:
        if today_count > 0:
            log(f"ℹ️  Last recorded scrape (selected sources): {last_ts} IST")
            choice = input(
                f"Data exists for today ({today_count:,} records). "
                f"Force full re-scrape (y), Exit (n), or Recheck missing gaps (r)? (y/n/r): "
            ).strip().lower()

            if choice == "n":
                log(f"Pipeline terminated. Existing records: {today_count:,}.")
                return
            elif choice == "r":
                log("🔄 Recheck mode enabled. Executing DB-driven gap-fill pass.")
                mode = "r"
                force_rescrape = False
            elif choice == "y":
                log("\n⚠️  Existing records detected for today. Choose how to handle them:")
                log("    (y) Overwrite : DELETE today's existing rows for selected source(s) first, then scrape fresh (no duplicates)")
                log("    (r) Rewrite   : Keep existing rows and force re-scrape on top (WARNING: appends duplicate rows)")
                log("    (n) Cancel    : Exit without making any changes")
                force_choice = input("Select force action (y/n/r): ").strip().lower()

                if force_choice == "y":
                    deleted = delete_date_records(today_ist, selected_source_names)
                    log(f"🗑️  Overwrite confirmed: deleted {deleted:,} existing row(s) for {today_ist}.")
                    mode = "overwrite"
                    force_rescrape = False
                elif force_choice == "r":
                    log("⚠️  Rewrite confirmed: keeping existing rows and forcing fresh scrape on top.")
                    mode = "rewrite"
                    force_rescrape = True
                elif force_choice == "n":
                    log("Cancelled. No changes were made.")
                    return
                else:
                    log("Invalid selection. Aborting.")
                    return
            else:
                log("Invalid selection. Aborting.")
                return
        else:
            log(f"Starting fresh overnight collection for {today_ist}...")

        set_system_keep_awake(True)
        enable_sqlite_wal(DB_PATH)

        initial_skip_push = args.no_auto_publish or args.db_only or (bool(args.sources) and not args.auto_publish)
        if args.sources and not args.no_auto_publish and not args.db_only and not args.auto_publish:
            log("ℹ️ Auto-push starts OFF for --sources subset (type 'push' live or pass --auto-publish to enable).")

        sched_result = run_priority_scheduler(
            selected_scrapers=selected_scrapers,
            max_workers=max_workers,
            today_ist=today_ist,
            mode=mode,
            initial_force_rescrape=force_rescrape,
            cutoff_dt=cutoff_dt,
            inline_logs=args.inline_logs,
            initial_skip_git_push=initial_skip_push,
            initial_db_only=args.db_only,
        )

        duration_min = (time.monotonic() - start_mono) / 60.0
        summary = print_daily_report(today_ist, selected_scrapers=selected_scrapers, show_missing=True)

        skip_push = sched_result["skip_git_push"]
        db_only = sched_result["db_only"]
        cutoff_hit = sched_result["cutoff_hit"]
        stop_mode = sched_result["stop_mode"]
        stop_reason = sched_result["stop_reason"]

        publish_summary = (
            compute_coverage_summary(today_ist, selected_scrapers=None)
            if (args.sources and not skip_push)
            else summary
        )

        publish_notes = run_publish_pipeline(
            today_ist=today_ist,
            summary=publish_summary,
            min_coverage_pct=args.min_coverage,
            skip_git_push=skip_push,
            db_only=db_only,
            verify_db_integrity=(stop_mode == "force"),
        )
        finalized_in_publish = True

        tg_ok, tg_msg = send_telegram_message(
            build_telegram_summary(
                publish_summary,
                duration_min,
                publish_notes,
                cutoff_hit=cutoff_hit,
                stop_reason=stop_reason,
            )
        )
        log(f"{'📲' if tg_ok else 'ℹ️'} {tg_msg}")

        log("=" * 74)
        status_word = "Stopped Cleanly" if stop_mode else "Finished"
        log(
            f"🎉 Pipeline {status_word} in {duration_min:.1f}m | "
            f"{summary['overall_slots_done']}/{summary['overall_slots_total']} slots ({summary['overall_pct']:.1f}%)"
        )
        log("=" * 74)

    except KeyboardInterrupt:
        log("\n🛑 Pipeline interrupted by user. Cleaning up DB and lockfile...")
    finally:
        if not finalized_in_publish:
            finalize_sqlite_for_git(DB_PATH)
        set_system_keep_awake(False)
        lock.release()


if __name__ == "__main__":
    run_pipeline()