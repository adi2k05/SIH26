import argparse
import concurrent.futures
import os
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

DB_PATH = "airfare_index.db"
IST = timezone(timedelta(hours=5, minutes=30))
DEFAULT_WORKERS = 3

TOP_20_ROUTES = [
    "DEL-BOM", "BOM-DEL", "DEL-BLR", "BLR-DEL",
    "BOM-BLR", "BLR-BOM", "DEL-HYD", "HYD-DEL",
    "DEL-CCU", "CCU-DEL", "DEL-GOI", "BOM-GOI",
    "DEL-MAA", "MAA-DEL", "BOM-MAA", "MAA-BOM",
    "BLR-HYD", "HYD-BLR", "DEL-AMD", "AMD-DEL",
]
ADVANCE_WINDOWS = [1, 7, 15, 30, 45]

# Scrapers that must ONLY run in headless mode (skips broken visible pass)
HEADLESS_ONLY_SCRAPERS = {
    "scraper_akasa.py",
}

# High-security scrapers with internal 30-min circuit breakers.
# They run in a dedicated lane so their 30-min rests never block the standard pool.
HIGH_SECURITY_SCRAPERS = [
    "scraper_airindia_new.py",
    "scraper_airindiaexp_new.py",
]

STANDARD_SCRAPERS = [
    "scraper_goibibo.py",
    "scraper_mmt.py",
    "scraper_indigo.py",
    "scraper_emt.py",
    "scraper_yatra.py",
    # "scraper_spicejet.py",
    "scraper_akasa.py",
    "scraper_ct.py",
    "scraper_ixigo.py",
]

# Source registry for --report (source_name, require_non_null_fare)
REPORT_SOURCES = [
    ("Goibibo", False),
    ("MakeMyTrip", False),
    ("IndiGo Direct", True),
    ("EaseMyTrip", False),
    ("Yatra", True),
    ("Akasa Direct", False),
    ("Cleartrip", False),
    ("Ixigo", False),
    ("Air India Direct", False),
    ("Air India Express Direct", False),
]

_print_lock = threading.Lock()


def log(msg: str) -> None:
    with _print_lock:
        print(msg, flush=True)


def enable_sqlite_wal():
    """Enables Write-Ahead Logging (WAL) and busy timeout for safe concurrent writes."""
    try:
        with sqlite3.connect(DB_PATH, timeout=30) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout = 30000;")
    except Exception:
        pass


def get_today_ist_stats():
    """Calculates current date in IST and queries records captured today."""
    today_ist = datetime.now(IST).strftime("%Y-%m-%d")

    if not os.path.exists(DB_PATH):
        return today_ist, 0, None

    try:
        with sqlite3.connect(DB_PATH, timeout=30) as conn:
            c = conn.cursor()
            c.execute(
                """
                SELECT COUNT(*), MAX(timestamp)
                FROM raw_fares
                WHERE date(timestamp) = ?
                """,
                (today_ist,),
            )
            count, last_ts = c.fetchone()
            return today_ist, (count or 0), last_ts
    except Exception:
        return today_ist, 0, None


def print_daily_report(target_date: str | None = None) -> None:
    report_date = target_date or datetime.now(IST).strftime("%Y-%m-%d")
    total_slots = len(TOP_20_ROUTES) * len(ADVANCE_WINDOWS)
    valid_routes = set(TOP_20_ROUTES)
    valid_windows = set(ADVANCE_WINDOWS)

    if not os.path.exists(DB_PATH):
        log(f"⚠️ Database not found: {DB_PATH}")
        return

    with sqlite3.connect(DB_PATH, timeout=30) as conn:
        c = conn.cursor()
        try:
            c.execute(
                """
                SELECT ota_source, route, advance_window_days,
                       COUNT(*) AS total_rows,
                       SUM(CASE WHEN total_fare IS NOT NULL THEN 1 ELSE 0 END) AS valid_rows
                FROM raw_fares
                WHERE date(timestamp) = ?
                GROUP BY ota_source, route, advance_window_days
                """,
                (report_date,),
            )
            rows = c.fetchall()
        except sqlite3.OperationalError:
            log("⚠️ raw_fares table not found in database.")
            return

    stats = {src: {"total": 0, "valid": 0, "slots": set()} for src, _ in REPORT_SOURCES}
    require_map = dict(REPORT_SOURCES)

    for src, route, win, total_rows, valid_rows in rows:
        if src not in stats:
            stats[src] = {"total": 0, "valid": 0, "slots": set()}
        stats[src]["total"] += int(total_rows or 0)
        stats[src]["valid"] += int(valid_rows or 0)
        if route in valid_routes and win in valid_windows:
            if not require_map.get(src, False) or int(valid_rows or 0) > 0:
                stats[src]["slots"].add((route, int(win)))

    log("\n" + "=" * 78)
    log(f"📊 DAILY COVERAGE REPORT | IST Date: {report_date} | Target: {total_slots} slots/source")
    log("=" * 78)
    log(f"{'Source':<26} {'Total Rows':>11} {'Valid Fares':>12} {'Slots':>10} {'Completion':>12}")
    log("-" * 78)

    grand_total, grand_valid, grand_slots = 0, 0, 0
    for src, _ in REPORT_SOURCES:
        d = stats[src]
        t_cnt, v_cnt, s_cnt = d["total"], d["valid"], len(d["slots"])
        pct = (s_cnt / total_slots) * 100.0 if total_slots else 0.0
        grand_total += t_cnt
        grand_valid += v_cnt
        grand_slots += s_cnt
        log(f"{src:<26} {t_cnt:>11,} {v_cnt:>12,} {f'{s_cnt}/{total_slots}':>10} {pct:>11.1f}%")

    overall_slots = total_slots * len(REPORT_SOURCES)
    overall_pct = (grand_slots / overall_slots) * 100.0 if overall_slots else 0.0
    log("-" * 78)
    log(
        f"{'TOTAL (10 Active Sources)':<26} {grand_total:>11,} {grand_valid:>12,} "
        f"{f'{grand_slots}/{overall_slots}':>10} {overall_pct:>11.1f}%"
    )
    log("=" * 78)


def execute_scraper(script_name, pass_type="Initial", headless=False):
    """Executes a scraper and injects headless/force flags dynamically."""
    env = os.environ.copy()
    if pass_type != "Initial":
        env["FORCE_RESCRAPE"] = "0"

    # Enforce headless-only policy for Akasa; keep all other scrapers headed
    headless = script_name in HEADLESS_ONLY_SCRAPERS

    env["HEADLESS_MODE"] = "1" if headless else "0"
    env["PYTHONUNBUFFERED"] = "1"

    creation_flags = subprocess.CREATE_NEW_CONSOLE if os.name == "nt" else 0

    try:
        process = subprocess.Popen(
            [sys.executable, script_name],
            env=env,
            creationflags=creation_flags,
        )
        process.wait()
        return process.returncode == 0
    except Exception as e:
        log(f"❌ Failed to execute {script_name}: {e}")
        return False


def run_worker_task(script_name, mode):
    """Worker slot for standard scrapers."""
    is_headless_only = script_name in HEADLESS_ONLY_SCRAPERS

    # Quick recheck ('r'): ONE pass and exit
    if mode == "r":
        log(f"🚀 [Worker Slot Acquired] Rechecking gaps for: {script_name}")
        execute_scraper(script_name, pass_type="Recheck", headless=is_headless_only)
        log(f"✅ Recheck finished for {script_name}.\n")
        return script_name

    # Headless-only scrapers (e.g. Akasa): run directly in headless mode
    if is_headless_only:
        log(f"🚀 [Worker Slot Acquired] Starting (Headless-Only): {script_name}")
        success_p1 = execute_scraper(script_name, pass_type="Initial", headless=True)
        if success_p1:
            log(f"✅ Primary headless run finished for {script_name}.")
        else:
            log(f"⚠️ Primary headless run had errors for {script_name}. Running gap recovery...")
            time.sleep(3)
            execute_scraper(script_name, pass_type="Recovery", headless=True)
        log(f"🔓 [Worker Slot Released] {script_name} finished. Freeing slot.\n")
        return script_name

    # Standard 2-pass workflow (Primary -> Immediate Gap Recovery)
    log(f"🚀 [Worker Slot Acquired] Starting: {script_name}")

    success_p1 = execute_scraper(script_name, pass_type="Initial", headless=False)
    if success_p1:
        log(f"✅ Primary run finished for {script_name}.")
    else:
        log(f"⚠️ Primary run had errors for {script_name}. Preparing immediate recovery sweep...")

    time.sleep(3)

    log(f"🔄 Immediate Recovery Sweep: Rechecking missing gaps for {script_name}...")
    success_p2 = execute_scraper(script_name, pass_type="Recovery", headless=False)
    if success_p2:
        log(f"🎯 Immediate recovery complete for {script_name}.")

    log(f"🔓 [Worker Slot Released] {script_name} finished both passes. Freeing slot.\n")
    return script_name


def run_high_security_task(script_name, mode):
    """
    Dedicated lane for Air India & Air India Express.
    Runs in visible mode with internal 30-min circuit breakers so it never blocks the standard pool.
    """
    pass_type = "Recheck" if mode == "r" else "Initial"
    log(f"🛡️ [High-Security Lane] Launching {script_name} (self-healing 30m circuit breaker active)...")
    ok = execute_scraper(script_name, pass_type=pass_type, headless=False)
    if ok:
        log(f"✅ [High-Security Lane] {script_name} completed cleanly.")
    else:
        log(f"⚠️ [High-Security Lane] {script_name} exited with warnings/errors.")
    return script_name


def run_pipeline():
    parser = argparse.ArgumentParser(description="MoSPI AirfareX Dual-Lane Data Pipeline")
    parser.add_argument(
        "--worker", "--workers",
        dest="workers",
        type=int,
        default=DEFAULT_WORKERS,
        help=f"Max concurrent terminals in standard pool (default: {DEFAULT_WORKERS})",
    )
    parser.add_argument(
        "--report",
        action="store_true",
        help="Show per-source daily coverage report (20 routes x 5 windows = 100 slots) and exit",
    )
    parser.add_argument(
        "--date",
        type=str,
        default=None,
        help="Target date (YYYY-MM-DD) for --report (default: today IST)",
    )
    args = parser.parse_args()

    enable_sqlite_wal()

    if args.report:
        print_daily_report(args.date)
        return

    max_workers = max(1, args.workers)
    today_ist, today_count, last_ts = get_today_ist_stats()

    log("=" * 68)
    log(f"✈️  MoSPI AirfareX Data Pipeline (Dual-Lane | {max_workers} Workers) | {today_ist}")
    log("=" * 68)

    choice = "fresh"
    if today_count > 0:
        log(f"ℹ️  Last recorded scrape: {last_ts} IST")
        choice = input(
            f"Data exists for today ({today_count} records). Force full re-scrape (y), Exit (n), or Recheck missing gaps (r)? (y/n/r): "
        ).strip().lower()

        if choice == "n":
            log(f"Pipeline terminated. Existing records: {today_count}.")
            return
        elif choice == "r":
            log("🔄 Recheck mode enabled. Executing gap-fill pass.")
            os.environ["FORCE_RESCRAPE"] = "0"
        elif choice == "y":
            log("⚠️  Force mode enabled. Overwriting checkpoints.")
            os.environ["FORCE_RESCRAPE"] = "1"
        else:
            log("Invalid selection. Aborting.")
            return
    else:
        log(f"Starting fresh daily collection for {today_ist}...")
        os.environ["FORCE_RESCRAPE"] = "0"

    valid_standard = [s for s in STANDARD_SCRAPERS if os.path.exists(s)]
    valid_high_sec = [s for s in HIGH_SECURITY_SCRAPERS if os.path.exists(s)]

    for m in set(STANDARD_SCRAPERS + HIGH_SECURITY_SCRAPERS) - set(valid_standard + valid_high_sec):
        log(f"⚠️  Skipping {m}: script file not found.")

    # --- LAUNCH HIGH-SECURITY LANE IN PARALLEL (NON-BLOCKING TO STANDARD POOL) ---
    high_sec_executor = None
    high_sec_futures = {}
    if valid_high_sec:
        log("\n" + "#" * 68)
        log(f"▶ HIGH-SECURITY LANE: {', '.join(valid_high_sec)} (Independent Background Pool)")
        log("#" * 68)
        high_sec_executor = concurrent.futures.ThreadPoolExecutor(max_workers=len(valid_high_sec))
        high_sec_futures = {
            high_sec_executor.submit(run_high_security_task, script, choice): script
            for script in valid_high_sec
        }

    # --- PHASE 1: STANDARD PARALLEL PROCESSING ---
    log("\n" + "#" * 68)
    log(f"▶ STAGE 1: Standard Parallel Pool (Capacity: {max_workers} Terminals)")
    log("#" * 68)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(run_worker_task, script, choice): script for script in valid_standard}
        for future in concurrent.futures.as_completed(futures):
            script = futures[future]
            try:
                future.result()
            except Exception as e:
                log(f"❌ Exception in worker thread for {script}: {e}")

    # --- IF USER SELECTED 'R', WAIT FOR HIGH-SECURITY LANE AND EXIT ---
    if choice == "r":
        if high_sec_executor:
            log("\n⏳ Waiting for High-Security Lane (Air India / AI Express) to finish...")
            for fut in concurrent.futures.as_completed(high_sec_futures):
                try:
                    fut.result()
                except Exception as e:
                    log(f"❌ High-Security Lane exception: {e}")
            high_sec_executor.shutdown(wait=True)

        print_daily_report(today_ist)
        _, final_count, _ = get_today_ist_stats()
        log("\n" + "=" * 68)
        log(f"🎉 Quick Recheck Complete! Total secured records: {final_count}")
        log("=" * 68)
        return

    # Subsequent passes must not force overwrite
    os.environ["FORCE_RESCRAPE"] = "0"

    _, mid_count, _ = get_today_ist_stats()
    log("\n" + "=" * 68)
    log(f"📊 Standard Parallel Stage Complete. Records collected so far: {mid_count}")
    log("=" * 68)

    # --- PHASE 2: FINAL UNIFIED SWEEP (STANDARD SCRAPERS ONLY) ---
    log("\n" + "#" * 68)
    log("▶ STAGE 2: Final System Sweep (Standard Scrapers Sequential Verification)")
    log("#" * 68)
    log("Scanning across standard sources sequentially to seal any remaining route gaps...\n")

    for script in valid_standard:
        log(f"🔍 [Final Verification] Checking {script} in main console...")
        try:
            env = os.environ.copy()
            env["HEADLESS_MODE"] = "1" if script in HEADLESS_ONLY_SCRAPERS else "0"
            env["FORCE_RESCRAPE"] = "0"
            subprocess.run([sys.executable, script], env=env, check=True)
            log(f"✅ Verified {script}.\n")
        except subprocess.CalledProcessError as e:
            log(f"❌ Error during final verification of {script}: {e}\n")
        time.sleep(2)

    # --- WAIT FOR HIGH-SECURITY LANE TO FINISH ---
    if high_sec_executor:
        log("\n⏳ Waiting for High-Security Lane (Air India / AI Express) to finish...")
        for fut in concurrent.futures.as_completed(high_sec_futures):
            script = high_sec_futures[fut]
            try:
                fut.result()
            except Exception as e:
                log(f"❌ High-Security Lane exception for {script}: {e}")
        high_sec_executor.shutdown(wait=True)

    print_daily_report(today_ist)
    _, final_count, _ = get_today_ist_stats()
    log("=" * 68)
    log(f"🎉 All Pipeline Phases Complete! Total secured records: {final_count}")
    log("=" * 68)


if __name__ == "__main__":
    run_pipeline()