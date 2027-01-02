from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta, timezone
from typing import Optional
import glob
import json
import math
import os
import sqlite3
import threading

from fastapi import FastAPI, Query, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

IST = timezone(timedelta(hours=5, minutes=30))
STREAM_BATCH_SIZE = 1000
ARCHIVE_MANIFEST_PATH = "archive_manifest.json"
RAW_FARES_COLUMNS = (
    "id",
    "timestamp",
    "airline",
    "flight_number",
    "route",
    "advance_window_days",
    "base_fare",
    "taxes_fees",
    "total_fare",
    "ota_source",
    "departure_time",
)

_catalog_lock = threading.Lock()
_catalog_compute_lock = threading.Lock()
_catalog_cache = {
    "signature": None,
    "shards": None,
    "stats": None,
    "computing": False,
}


def _discover_db_files() -> list[str]:
    files = []
    if os.path.exists("airfare_index.db"):
        files.append("airfare_index.db")
    archive_dbs = sorted(
        f for f in glob.glob("*_airfare_index.db") if f != "airfare_index.db"
    )
    files.extend(archive_dbs)
    return files


def _get_catalog_signature():
    sig = []
    for path in _discover_db_files():
        try:
            st = os.stat(path)
            sig.append((path, st.st_mtime_ns, st.st_size))
        except OSError:
            continue
    if os.path.exists(ARCHIVE_MANIFEST_PATH):
        try:
            st = os.stat(ARCHIVE_MANIFEST_PATH)
            sig.append((ARCHIVE_MANIFEST_PATH, st.st_mtime_ns, st.st_size))
        except OSError:
            pass
    return tuple(sig)


def _load_cold_manifest_shards(local_db_names: set[str]) -> list[dict]:
    """Loads cold-archived shard metadata from archive_manifest.json (skips any shard still present locally)."""
    if not os.path.exists(ARCHIVE_MANIFEST_PATH):
        return []
    try:
        with open(ARCHIVE_MANIFEST_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        cold = []
        for item in data.get("cold_shards", []):
            fname = os.path.basename(str(item.get("filename") or ""))
            if fname and fname not in local_db_names:
                cold.append(item)
        return cold
    except Exception:
        return []


def _open_readonly_conn(db_path: str) -> sqlite3.Connection:
    """Opens a SINGLE SQLite shard with strict low-RAM pragmas for Render's 512 MB tier."""
    conn = sqlite3.connect(db_path, timeout=30)
    conn.execute("PRAGMA query_only = ON;")
    conn.execute("PRAGMA temp_store = FILE;")
    conn.execute("PRAGMA cache_size = -1500;")  # ~1.5 MB cap
    conn.execute("PRAGMA mmap_size = 0;")       # Prevent large DB files from inflating RSS
    return conn


def _scan_shards_and_stats():
    """
    Scans each SQLite shard sequentially one at a time (never using ATTACH DATABASE,
    eliminating SQLite's 10-database limit forever) and folds in cold-shard totals
    from archive_manifest.json so the dashboard always shows exact 1-year totals.
    """
    db_files = _discover_db_files()
    local_names = {os.path.basename(p) for p in db_files}
    shards = []
    hot_total_records = 0
    latest_ts = None

    for path in db_files:
        try:
            with closing(_open_readonly_conn(path)) as conn:
                row = conn.execute(
                    "SELECT COUNT(*), MIN(timestamp), MAX(timestamp) FROM raw_fares"
                ).fetchone()
                cnt = int(row[0] or 0)
                min_ts, max_ts = row[1], row[2]
                shards.append(
                    {
                        "path": path,
                        "count": cnt,
                        "min_ts": min_ts,
                        "max_ts": max_ts,
                    }
                )
                hot_total_records += cnt
                if max_ts and (latest_ts is None or max_ts > latest_ts):
                    latest_ts = max_ts
        except sqlite3.Error:
            continue

    shards.sort(key=lambda s: (s["min_ts"] or "9999-12-31", s["path"]))

    cold_shards = _load_cold_manifest_shards(local_names)
    cold_total_records = sum(int(c.get("row_count") or 0) for c in cold_shards)
    for c in cold_shards:
        c_max = c.get("max_ts")
        if c_max and (latest_ts is None or c_max > latest_ts):
            latest_ts = c_max

    total_records = hot_total_records + cold_total_records

    if latest_ts:
        date_part = latest_ts.split(" ")[0]
        try:
            dt_obj = datetime.strptime(date_part, "%Y-%m-%d")
            latest_date_str = dt_obj.strftime("%b %d, %Y")
            latest_date_iso = date_part
            next_date_part = (dt_obj + timedelta(days=1)).strftime("%Y-%m-%d")

            today_records = 0
            for shard in shards:
                if shard["max_ts"] and shard["max_ts"] >= date_part:
                    try:
                        with closing(_open_readonly_conn(shard["path"])) as conn:
                            c_val = conn.execute(
                                "SELECT COUNT(*) FROM raw_fares WHERE timestamp >= ? AND timestamp < ?",
                                (date_part, next_date_part),
                            ).fetchone()[0]
                            today_records += int(c_val or 0)
                    except sqlite3.Error:
                        continue
        except ValueError:
            now_ist = datetime.now(IST)
            latest_date_str = now_ist.strftime("%b %d, %Y")
            latest_date_iso = now_ist.strftime("%Y-%m-%d")
            today_records = 0
    else:
        now_ist = datetime.now(IST)
        latest_date_str = now_ist.strftime("%b %d, %Y")
        latest_date_iso = now_ist.strftime("%Y-%m-%d")
        today_records = 0

    stats = {
        "latest_date": latest_date_str,
        "latest_date_iso": latest_date_iso,
        "total_records": f"{total_records:,}+" if total_records else "0",
        "today_records": f"{today_records:,}+" if today_records else "0",
        "total_records_int": int(total_records),
        "today_records_int": int(today_records),
        "hot_shards": len(shards),
        "cold_shards": len(cold_shards),
    }
    return shards, stats


def _refresh_catalog_single_flight(target_sig):
    """Single-flight refresh so concurrent requests never launch duplicate scans."""
    with _catalog_compute_lock:
        with _catalog_lock:
            if (
                _catalog_cache["shards"] is not None
                and _catalog_cache["signature"] == target_sig
            ):
                _catalog_cache["computing"] = False
                return _catalog_cache["shards"], _catalog_cache["stats"]

        shards, stats = _scan_shards_and_stats()
        with _catalog_lock:
            _catalog_cache["signature"] = target_sig
            _catalog_cache["shards"] = shards
            _catalog_cache["stats"] = stats
            _catalog_cache["computing"] = False
        return shards, stats


def get_shard_catalog(blocking: bool = True):
    """Returns (shards, stats). Non-blocking mode triggers a background refresh if stale."""
    sig = _get_catalog_signature()
    with _catalog_lock:
        if _catalog_cache["shards"] is not None and _catalog_cache["signature"] == sig:
            return _catalog_cache["shards"], _catalog_cache["stats"]

        if not blocking:
            if not _catalog_cache["computing"]:
                _catalog_cache["computing"] = True
                threading.Thread(
                    target=_refresh_catalog_single_flight,
                    args=(sig,),
                    daemon=True,
                ).start()
            return _catalog_cache["shards"], _catalog_cache["stats"]

    return _refresh_catalog_single_flight(sig)


def select_matching_shards(
    min_ts_bound: Optional[str] = None,
    max_ts_exclusive: Optional[str] = None,
) -> list[str]:
    """Prunes SQLite shards whose [min_ts, max_ts] range cannot overlap the query window."""
    shards, _ = get_shard_catalog(blocking=True)
    if not shards:
        return []

    selected = []
    for shard in shards:
        s_min = shard["min_ts"]
        s_max = shard["max_ts"]
        if not s_min or not s_max:
            continue
        if min_ts_bound is not None and s_max < min_ts_bound:
            continue
        if max_ts_exclusive is not None and s_min >= max_ts_exclusive:
            continue
        selected.append(shard["path"])
    return selected


@asynccontextmanager
async def lifespan(app: FastAPI):
    get_shard_catalog(blocking=False)
    yield


app = FastAPI(
    title="AirfareX API",
    docs_url="/swagger",
    redoc_url="/redoc",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


DOCUMENTATION_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>AirfareX API — Developer Documentation</title>
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;600&family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
    <style>
        :root {
            --primary: #2563eb;
            --primary-dark: #1d4ed8;
            --bg-main: #f8fafc;
            --bg-card: #ffffff;
            --code-bg: #0f172a;
            --text-dark: #0f172a;
            --text-muted: #64748b;
            --border: #e2e8f0;
            --get-color: #059669;
            --get-bg: #ecfdf5;
            --map-bg: #0d1117;
        }
        * { box-sizing: border-box; margin: 0; padding: 0; }
        
        /* --- DYNAMIC BREATHING BACKGROUND --- */
        body {
            font-family: 'Inter', -apple-system, sans-serif;
            background: linear-gradient(-45deg, #f8fafc, #eff6ff, #f1f5f9, #e0e7ff);
            background-size: 400% 400%;
            animation: gradientBG 15s ease infinite;
            color: var(--text-dark);
            line-height: 1.6;
            overflow-x: hidden;
            scroll-behavior: smooth;
        }
        @keyframes gradientBG { 0% { background-position: 0% 50%; } 50% { background-position: 100% 50%; } 100% { background-position: 0% 50%; } }
        
        /* --- AVIATION SPLASH SCREEN --- */
        #splash-screen {
            position: fixed; top: 0; left: 0; width: 100vw; height: 100vh;
            background: radial-gradient(circle at center, #1e293b, #0f172a);
            z-index: 9999; display: flex; flex-direction: column; justify-content: center; align-items: center;
            transition: opacity 0.8s cubic-bezier(0.16, 1, 0.3, 1), visibility 0.8s;
        }
        .aviation-loader { position: relative; width: 120px; height: 120px; display: flex; justify-content: center; align-items: center; margin-bottom: 24px; }
        .plane-svg { width: 64px; height: 64px; z-index: 2; animation: planeHover 2s ease-in-out infinite alternate; filter: drop-shadow(0 0 12px rgba(56, 189, 248, 0.8)); }
        .radar-ping { position: absolute; width: 100%; height: 100%; border: 2px solid #38bdf8; border-radius: 50%; animation: radarPing 1.5s ease-out infinite; opacity: 0; }
        .splash-text { color: #f8fafc; font-family: 'JetBrains Mono', monospace; font-size: 15px; letter-spacing: 0.1em; font-weight: 600; text-transform: uppercase; text-shadow: 0 0 10px rgba(56, 189, 248, 0.5); }
        .progress-bar { width: 240px; height: 4px; background: rgba(255,255,255,0.1); border-radius: 4px; margin-top: 20px; overflow: hidden; box-shadow: inset 0 1px 2px rgba(0,0,0,0.5); }
        .progress-fill { height: 100%; background: linear-gradient(90deg, #38bdf8, #2563eb); width: 0%; animation: fillProgress 1.6s cubic-bezier(0.8, 0, 0.2, 1) forwards; box-shadow: 0 0 10px #38bdf8; }
        
        @keyframes radarPing { 0% { transform: scale(0.2); opacity: 1; border-width: 4px; } 100% { transform: scale(1.5); opacity: 0; border-width: 1px; } }
        @keyframes planeHover { 0% { transform: translateY(8px) rotate(-8deg) scale(0.95); } 100% { transform: translateY(-8px) rotate(8deg) scale(1.05); } }
        @keyframes fillProgress { 0% { width: 0%; } 100% { width: 100%; } }
        
        /* --- HEAVY CONTENT ANIMATIONS --- */
        @keyframes slideInUpHeavy { from { opacity: 0; transform: translateY(60px) scale(0.95); } to { opacity: 1; transform: translateY(0) scale(1); } }
        @keyframes pulse-green { 0% { box-shadow: 0 0 0 0 rgba(16, 185, 129, 0.7); } 70% { box-shadow: 0 0 0 8px rgba(16, 185, 129, 0); } 100% { box-shadow: 0 0 0 0 rgba(16, 185, 129, 0); } }
        @keyframes float { 0%, 100% { transform: translateY(0) rotate(0deg); } 50% { transform: translateY(-4px) rotate(6deg); } }
        @keyframes typing { 0%, 20% { content: '.'; } 40%, 60% { content: '..'; } 80%, 100% { content: '...'; } }
        @keyframes gradientShift { 0% { background-position: 0% 50%; } 50% { background-position: 100% 50%; } 100% { background-position: 0% 50%; } }
        @keyframes flow { from { stroke-dashoffset: 24; } to { stroke-dashoffset: 0; } }
        @keyframes dash { to { stroke-dashoffset: 0; } }

        .animated-section { animation: slideInUpHeavy 0.9s cubic-bezier(0.16, 1, 0.3, 1) forwards; opacity: 0; will-change: transform, opacity; }
        .delay-1 { animation-delay: 0.15s; }
        .delay-2 { animation-delay: 0.3s; }
        .delay-3 { animation-delay: 0.45s; }
        .delay-4 { animation-delay: 0.6s; }

        .status-dot { height: 10px; width: 10px; background-color: #10b981; border-radius: 50%; display: inline-block; margin-right: 8px; animation: pulse-green 2s infinite; }
        .float-emoji { display: inline-block; animation: float 4s ease-in-out infinite; transform-origin: center; }
        .typing-dots::after { content: '.'; display: inline-block; width: 1em; text-align: left; animation: typing 1.5s infinite; }

        /* Interactive Tooltips */
        .tooltip { position: relative; cursor: help; border-bottom: 2px dashed var(--text-muted); transition: all 0.3s ease; font-weight: 600; color: #334155; }
        .tooltip:hover { color: var(--primary); border-bottom-color: var(--primary); text-shadow: 0 0 12px rgba(37, 99, 235, 0.2); }
        .tooltip::after { content: attr(data-tooltip); position: absolute; bottom: 130%; left: 50%; transform: translateX(-50%) scale(0.9); opacity: 0; pointer-events: none; background: #0f172a; color: #f8fafc; padding: 10px 14px; border-radius: 8px; font-size: 13px; font-weight: 600; white-space: nowrap; box-shadow: 0 10px 25px -5px rgba(0, 0, 0, 0.3); transition: all 0.3s cubic-bezier(0.34, 1.56, 0.64, 1); z-index: 50; }
        .tooltip::before { content: ''; position: absolute; bottom: 110%; left: 50%; transform: translateX(-50%) scale(0.9); border-width: 7px; border-style: solid; border-color: #0f172a transparent transparent transparent; opacity: 0; transition: all 0.3s cubic-bezier(0.34, 1.56, 0.64, 1); }
        .tooltip:hover::after, .tooltip:hover::before { opacity: 1; transform: translateX(-50%) scale(1); }

        /* Header & Nav */
        header { background: rgba(255, 255, 255, 0.85); backdrop-filter: blur(16px); border-bottom: 1px solid rgba(226, 232, 240, 0.8); padding: 18px 48px; display: flex; align-items: center; justify-content: space-between; position: sticky; top: 0; z-index: 100; box-shadow: 0 4px 20px -2px rgba(0, 0, 0, 0.05); transition: all 0.3s; }
        .brand { display: flex; align-items: center; font-weight: 800; font-size: 1.25rem; color: #0f172a; letter-spacing: -0.02em; }
        .badge-version { background: linear-gradient(135deg, #e0f2fe, #bae6fd); color: #0369a1; font-size: 11px; padding: 4px 10px; border-radius: 999px; font-weight: 800; margin-left: 12px; border: 1px solid #7dd3fc; box-shadow: 0 2px 10px rgba(125, 211, 252, 0.3); text-transform: uppercase; letter-spacing: 0.05em; }
        .nav-links { display: flex; gap: 12px; }
        .nav-links a { color: #475569; text-decoration: none; font-size: 14px; font-weight: 700; padding: 8px 16px; border-radius: 8px; transition: all 0.3s cubic-bezier(0.16, 1, 0.3, 1); background: transparent; position: relative; overflow: hidden; }
        .nav-links a::after { content: ''; position: absolute; bottom: 0; left: 0; width: 100%; height: 2px; background: var(--primary); transform: translateX(-100%); transition: transform 0.3s ease; }
        .nav-links a:hover::after { transform: translateX(0); }
        .nav-links a:hover { color: #0f172a; background: rgba(241, 245, 249, 0.8); transform: translateY(-1px); }
        
        .container { max-width: 1380px; margin: 0 auto; padding: 48px 32px 100px; display: grid; grid-template-columns: 280px 1fr; gap: 64px; }
        
        /* Sidebar (Heavy Hover Effects) */
        .sidebar { position: sticky; top: 110px; height: fit-content; padding-right: 16px; }
        .sidebar h4 { font-size: 12px; text-transform: uppercase; letter-spacing: 0.1em; color: #64748b; margin-bottom: 16px; font-weight: 800; margin-top: 32px; }
        .sidebar h4:first-child { margin-top: 0; }
        .sidebar ul { list-style: none; margin-bottom: 12px; }
        .sidebar li { margin-bottom: 4px; }
        .sidebar a { display: flex; align-items: center; gap: 12px; color: #475569; text-decoration: none; font-size: 14px; padding: 10px 14px; border-radius: 8px; transition: all 0.3s cubic-bezier(0.16, 1, 0.3, 1); font-weight: 600; border-left: 3px solid transparent; position: relative; z-index: 1; }
        .sidebar a::before { content: ''; position: absolute; top: 0; left: 0; width: 100%; height: 100%; background: linear-gradient(90deg, #eff6ff, transparent); border-radius: 8px; z-index: -1; opacity: 0; transition: opacity 0.3s; }
        .sidebar a:hover::before { opacity: 1; }
        .sidebar a:hover { color: var(--primary-dark); border-left: 4px solid var(--primary); transform: translateX(6px); box-shadow: 2px 4px 12px rgba(0,0,0,0.03); }
        
        .uptime-widget { margin-top: auto; padding: 20px; border-radius: 12px; background: linear-gradient(145deg, #ffffff, #f8fafc); border: 1px solid var(--border); box-shadow: 0 10px 25px -5px rgba(0,0,0,0.05); transition: transform 0.3s, box-shadow 0.3s; }
        .uptime-widget:hover { transform: translateY(-4px); box-shadow: 0 15px 30px -5px rgba(0,0,0,0.1); border-color: #cbd5e1; }
        .uptime-widget .title { font-size: 13px; font-weight: 800; color: #334155; display: flex; align-items: center; gap: 8px; margin-bottom: 10px; text-transform: uppercase; letter-spacing: 0.05em; }
        .uptime-widget .metric { font-size: 26px; font-weight: 900; color: #0f172a; font-family: 'JetBrains Mono', monospace; text-shadow: 0 2px 10px rgba(0,0,0,0.05); }
        .uptime-widget .sub { font-size: 12px; color: #64748b; margin-top: 6px; font-weight: 500; }

        .content { display: flex; flex-direction: column; gap: 56px; }
        
        /* Animated Gradient Typography */
        .intro h1 { font-size: 3.2rem; font-weight: 900; margin-bottom: 16px; letter-spacing: -0.03em; background: linear-gradient(90deg, #0f172a, #2563eb, #0ea5e9, #0f172a); background-size: 300% 300%; animation: gradientShift 6s ease infinite; -webkit-background-clip: text; -webkit-text-fill-color: transparent; line-height: 1.2; }
        .intro p { color: #475569; font-size: 1.15rem; line-height: 1.8; font-weight: 500; }
        
        .live-status-banner { margin-top: 32px; padding: 20px 28px; background: linear-gradient(135deg, #ecfdf5 0%, #ffffff 100%); border: 1px solid #a7f3d0; border-left: 5px solid #10b981; border-radius: 12px; display: flex; align-items: center; gap: 20px; box-shadow: 0 10px 30px -5px rgba(16, 185, 129, 0.15); transition: transform 0.3s; }
        .live-status-banner:hover { transform: translateY(-2px) scale(1.01); }
        .live-status-banner p { margin: 0; font-size: 15px; color: #064e3b; font-weight: 600; line-height: 1.7; }
        .live-status-banner strong { font-weight: 800; color: #047857; background: rgba(16, 185, 129, 0.1); padding: 2px 6px; border-radius: 4px; }

        /* Cards & Components (Aggressive Hover) */
        .meta-box { margin-top: 32px; padding: 28px; background: rgba(255, 255, 255, 0.9); backdrop-filter: blur(10px); border: 1px solid rgba(226, 232, 240, 0.8); border-radius: 16px; display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 40px; box-shadow: 0 4px 20px rgba(0, 0, 0, 0.03); transition: all 0.4s cubic-bezier(0.16, 1, 0.3, 1); }
        .meta-box:hover { border-color: #93c5fd; box-shadow: 0 20px 40px -10px rgba(37,99,235,0.15); transform: translateY(-5px); background: #ffffff; }
        .meta-item small { display: block; font-size: 12px; text-transform: uppercase; color: #64748b; font-weight: 800; margin-bottom: 10px; letter-spacing: 0.1em;}
        .meta-item span { font-weight: 700; font-size: 15.5px; line-height: 1.7; color: #0f172a; }
        
        .route-map-container { background: var(--map-bg); border-radius: 16px; padding: 32px; border: 1px solid #30363d; overflow: hidden; position: relative; box-shadow: inset 0 2px 30px rgba(0,0,0,0.5), 0 10px 30px rgba(0,0,0,0.1); transition: all 0.4s ease; }
        .route-map-container:hover { border-color: #4b5563; box-shadow: inset 0 2px 30px rgba(0,0,0,0.6), 0 20px 40px rgba(0,0,0,0.2); transform: translateY(-4px) scale(1.005); }
        .route-map-header { display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 24px; }
        .rm-title { color: #f0f6fc; font-size: 18px; font-weight: 800; letter-spacing: 0.08em; text-transform: uppercase; display: flex; align-items: center; gap: 12px;}
        .rm-title::before { content: ''; display: inline-block; width: 14px; height: 14px; background: #ea580c; border-radius: 50%; box-shadow: 0 0 15px #ea580c, 0 0 5px #ea580c; animation: pulse-green 2s infinite; }
        .rm-subtitle { color: #8b949e; font-size: 13px; margin-top: 6px; font-weight: 500; }
        .rm-stats { text-align: right; background: rgba(255,255,255,0.05); padding: 14px 20px; border-radius: 10px; border: 1px solid rgba(255,255,255,0.1); backdrop-filter: blur(5px); }
        .rm-stats-main { color: #10b981; font-family: 'JetBrains Mono', monospace; font-size: 15px; font-weight: 800; }
        .rm-stats-sub { color: #8b949e; font-size: 12px; margin-top: 6px; }
        
        .svg-map { width: 100%; height: 350px; }
        .map-node { fill: #38bdf8; transition: all 0.3s cubic-bezier(0.16, 1, 0.3, 1); cursor: pointer; }
        .map-node:hover { fill: #ffffff; r: 8; filter: drop-shadow(0 0 10px #ffffff); }
        .map-label { fill: #8b949e; font-size: 11px; font-family: 'Inter', sans-serif; font-weight: 700; pointer-events: none; transition: fill 0.3s; }
        .map-node:hover + .map-label { fill: #ffffff; }
        .map-path { stroke: rgba(56, 189, 248, 0.3); stroke-width: 1.5; fill: none; stroke-dasharray: 6 6; animation: flow 15s linear infinite; }
        .map-path-highlight { stroke: #ea580c; stroke-width: 3; fill: none; filter: drop-shadow(0 0 6px rgba(234, 88, 12, 0.8)); stroke-dasharray: 1000; stroke-dashoffset: 1000; animation: dash 2.5s cubic-bezier(0.16, 1, 0.3, 1) forwards; }
        
        .csv-exporter { background: #ffffff; border: 1px solid rgba(226, 232, 240, 0.8); border-radius: 16px; padding: 32px; box-shadow: 0 10px 25px -5px rgba(0, 0, 0, 0.05); margin-bottom: 24px; transition: all 0.4s cubic-bezier(0.16, 1, 0.3, 1); }
        .csv-exporter:hover { transform: translateY(-6px) scale(1.01); box-shadow: 0 25px 50px -12px rgba(37, 99, 235, 0.15); border-color: #93c5fd; }
        .csv-header { margin-bottom: 24px; }
        .csv-header h3 { color: #0f172a; font-size: 18px; margin-bottom: 8px; font-weight: 800; letter-spacing: -0.01em; }
        .csv-header p { color: #475569; font-size: 14.5px; font-weight: 500; }
        .csv-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 20px; margin-bottom: 32px; }
        .input-group { display: flex; flex-direction: column; gap: 8px; }
        .input-group label { font-size: 12px; font-weight: 800; color: #475569; text-transform: uppercase; letter-spacing: 0.05em; }
        .input-group select { padding: 12px 16px; border: 2px solid #e2e8f0; border-radius: 8px; font-size: 14px; font-weight: 600; font-family: 'Inter', sans-serif; color: #0f172a; background-color: #f8fafc; outline: none; transition: all 0.3s; cursor: pointer; }
        .input-group select:focus, .input-group select:hover { border-color: var(--primary); box-shadow: 0 0 0 4px rgba(37,99,235,0.1); background-color: #ffffff; transform: translateY(-1px); }
        .btn-download { background: linear-gradient(135deg, var(--primary), var(--primary-dark)); color: white; border: none; padding: 14px 28px; border-radius: 8px; font-size: 15px; font-weight: 800; cursor: pointer; transition: all 0.3s cubic-bezier(0.16, 1, 0.3, 1); display: flex; align-items: center; justify-content: center; gap: 10px; width: 100%; box-shadow: 0 4px 15px rgba(37,99,235,0.3); text-transform: uppercase; letter-spacing: 0.05em; }
        .btn-download:hover { transform: translateY(-3px) scale(1.02); box-shadow: 0 12px 25px rgba(37,99,235,0.4); background: linear-gradient(135deg, #3b82f6, #1e40af); }
        .btn-download:active { transform: translateY(1px); }

        .endpoint-card { background: var(--bg-card); border: 1px solid rgba(226, 232, 240, 0.8); border-radius: 16px; box-shadow: 0 4px 20px rgba(0,0,0,0.03); overflow: hidden; margin-bottom: 48px; transition: all 0.4s cubic-bezier(0.16, 1, 0.3, 1); }
        .endpoint-card:target { border-color: var(--primary); box-shadow: 0 0 0 4px rgba(37, 99, 235, 0.15), 0 20px 40px rgba(37, 99, 235, 0.1); transform: translateY(-5px); }
        .endpoint-card:hover { transform: translateY(-8px) scale(1.01); box-shadow: 0 25px 50px -12px rgba(37, 99, 235, 0.15); border-color: #93c5fd; }
        .endpoint-header { padding: 28px; border-bottom: 1px solid var(--border); background: linear-gradient(to right, #f8fafc, #ffffff); }
        .endpoint-title { display: flex; align-items: center; gap: 14px; margin-bottom: 12px; }
        .method-badge { background: linear-gradient(135deg, #10b981, #059669); color: #ffffff; font-weight: 800; font-size: 13px; padding: 6px 12px; border-radius: 6px; font-family: 'JetBrains Mono', monospace; box-shadow: 0 4px 10px rgba(16, 185, 129, 0.3); letter-spacing: 0.05em; }
        .endpoint-path { font-family: 'JetBrains Mono', monospace; font-weight: 700; font-size: 1.2rem; color: #0f172a; }
        .endpoint-desc { color: #475569; font-size: 15px; font-weight: 500; }
        .endpoint-body { padding: 28px; display: flex; flex-direction: column; gap: 32px; }
        h3 { font-size: 14px; text-transform: uppercase; letter-spacing: 0.08em; color: #64748b; margin-bottom: 16px; font-weight: 800; }
        table { width: 100%; border-collapse: separate; border-spacing: 0; font-size: 14px; text-align: left; border: 1px solid var(--border); border-radius: 8px; overflow: hidden; }
        th { background: #f1f5f9; padding: 14px 16px; font-weight: 700; color: #334155; border-bottom: 2px solid var(--border); text-transform: uppercase; font-size: 12px; letter-spacing: 0.05em; }
        td { padding: 16px; border-bottom: 1px solid var(--border); vertical-align: top; transition: background 0.2s; font-weight: 500; }
        tr:last-child td { border-bottom: none; }
        tr:hover td { background: #f8fafc; }
        .param-name { font-family: 'JetBrains Mono', monospace; font-weight: 700; color: #0284c7; }
        .param-type { font-family: 'JetBrains Mono', monospace; font-size: 12.5px; color: #64748b; background: #f1f5f9; padding: 2px 6px; border-radius: 4px; }
        .param-req { font-size: 11px; font-weight: 800; text-transform: uppercase; padding: 4px 8px; border-radius: 4px; letter-spacing: 0.05em; }
        .req-true { background: #fee2e2; color: #b91c1c; }
        .req-false { background: #f1f5f9; color: #475569; }
        
        .code-block-wrapper { position: relative; background: linear-gradient(145deg, #0f172a, #1e293b); border-radius: 12px; box-shadow: inset 0 2px 10px rgba(0,0,0,0.5), 0 10px 30px rgba(0,0,0,0.1); overflow: hidden; transition: all 0.3s cubic-bezier(0.16, 1, 0.3, 1); border: 1px solid #334155; }
        .code-block-wrapper:hover { transform: scale(1.015); box-shadow: inset 0 2px 10px rgba(0,0,0,0.5), 0 15px 40px rgba(37, 99, 235, 0.2); border-color: #475569; }
        .copy-btn { position: absolute; top: 14px; right: 14px; background: rgba(255, 255, 255, 0.1); border: 1px solid rgba(255, 255, 255, 0.2); color: #e2e8f0; padding: 6px 14px; border-radius: 6px; font-size: 13px; font-weight: 700; font-family: 'Inter', sans-serif; cursor: pointer; transition: all 0.3s; z-index: 10; display: flex; align-items: center; gap: 8px; backdrop-filter: blur(4px); }
        .copy-btn:hover { background: rgba(255, 255, 255, 0.25); color: #fff; transform: translateY(-2px); box-shadow: 0 4px 12px rgba(0,0,0,0.2); border-color: rgba(255,255,255,0.4); }
        .copy-btn:active { transform: translateY(1px); }
        .copy-btn.copied { background: #10b981; border-color: #10b981; color: #fff; box-shadow: 0 0 15px rgba(16,185,129,0.5); }
        .code-block { padding: 24px; padding-top: 50px; font-family: 'JetBrains Mono', monospace; font-size: 13.5px; overflow-x: auto; line-height: 1.7; color: #f8fafc; }
        .code-block code { color: #38bdf8; text-shadow: 0 0 2px rgba(56,189,248,0.3); }
        .code-header { font-size: 12px; color: #94a3b8; font-weight: 800; margin-bottom: 10px; display: block; text-transform: uppercase; letter-spacing: 0.1em; }
    </style>
</head>
<body>
    <!-- HEAVY AVIATION SPLASH SCREEN -->
    <div id="splash-screen">
        <div class="aviation-loader">
            <svg class="plane-svg" viewBox="0 0 24 24" fill="none" stroke="#38bdf8" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                <path d="M17.8 19.2 16 11l3.5-3.5C21 6 21.5 4 21 3c-1-.5-3 0-4.5 1.5L13 8 4.8 6.2c-.5-.1-.9.2-1.1.6L2.5 9l5.4 3.1L4.7 15.3 2 15l-1 1 3.1 2.3 2.3 3.1 1-1-.3-2.7 3.2-3.2 3.1 5.4 2.2-1.2c.4-.2.7-.6.6-1.1z"/>
            </svg>
            <div class="radar-ping"></div>
        </div>
        <div class="splash-text">Synchronizing AirfareX Pipeline...</div>
        <div class="progress-bar"><div class="progress-fill"></div></div>
    </div>

    <header>
        <div class="brand">
            <span class="status-dot"></span> <span class="float-emoji">✈️</span> AirfareX API
            <span class="badge-version">v2.0</span>
        </div>
        <div class="nav-links">
            <a href="#quickstart">Quickstart</a>
            <a href="#endpoint-raw">/raw (ML)</a>
            <a href="#endpoint-compare">/compare</a>
            <a href="#endpoint-matrix">/matrix</a>
            <a href="#endpoint-health">/health</a>
        </div>
    </header>

    <div class="container">
        <aside class="sidebar animated-section delay-1">
            <h4>Introduction</h4>
            <ul>
                <li><a href="#quickstart"><span class="sidebar-icon">🚀</span> Integration Guide</a></li>
                <li><a href="#architecture"><span class="sidebar-icon">⚙️</span> Architecture</a></li>
            </ul>
            
            <h4>Core Endpoints</h4>
            <ul>
                <li><a href="#endpoint-raw"><span class="sidebar-icon">📊</span> GET /api/fares/raw</a></li>
                <li><a href="#endpoint-compare"><span class="sidebar-icon">⚖️</span> GET /api/fares/compare</a></li>
                <li><a href="#endpoint-matrix"><span class="sidebar-icon">📈</span> GET /api/fares/matrix</a></li>
            </ul>

            <h4>Monitoring</h4>
            <ul>
                <li><a href="#endpoint-health"><span class="sidebar-icon">🩺</span> GET /health (Uptime)</a></li>
            </ul>

            <h4>Developer Resources</h4>
            <ul>
                <li><a href="/swagger"><span class="sidebar-icon">💻</span> Interactive Swagger UI</a></li>
                <li><a href="/redoc"><span class="sidebar-icon">📖</span> ReDoc Specs</a></li>
            </ul>

            <div class="uptime-widget">
                <div class="title"><span class="status-dot" style="height:7px; width:7px;"></span> Pipeline Status</div>
                <div class="metric">99.98%</div>
                <div class="sub">UptimeRobot Monitored</div>
            </div>
        </aside>

        <main class="content">
            <section class="intro animated-section delay-2">
                <h1 id="architecture">API Reference</h1>
                <p>Welcome to the <strong>Airfare Price Index (APIx)</strong> programmatic interface. All endpoints return JSON payloads filtered for clean analytical and <span class="tooltip" data-tooltip="Optimized for Pandas DataFrames & scikit-learn">machine learning integration</span>.</p>
                
                <div class="live-status-banner">
                    <span class="status-dot"></span>
                    <p><strong>System Live & Superior Data Integrity:</strong> This API holds over <strong id="stat-total">{{TOTAL_RECORDS}}</strong> total historical records. As of <strong id="stat-date">{{LATEST_DATE}}</strong>, the pipeline successfully synchronized <strong id="stat-today">{{TODAY_RECORDS}}</strong> live market records.</p>
                </div>

                <div class="meta-box">
                    <div class="meta-item">
                        <small>Data Sources (OTAs & Direct)</small>
                        <span>
                            <span class="tooltip" data-tooltip="Aggregators: MakeMyTrip, Goibibo, Yatra, EaseMyTrip, Cleartrip, Ixigo">OTAs</span> &bull; 
                            <span class="tooltip" data-tooltip="Carriers: Air India, Air India Express, IndiGo, Akasa Air, SpiceJet">Airlines</span>
                        </span>
                    </div>
                    <div class="meta-item">
                        <small>Coverage & Scope</small>
                        <span><span class="tooltip" data-tooltip="Top hubs: DEL-BOM, BLR-DEL, HYD-DEL, etc.">20 Sectors</span> &bull; T+1 to T+45 Days</span>
                    </div>
                    <div class="meta-item">
                        <small>Latency</small>
                        <span><span class="tooltip" data-tooltip="SQLite with Indexing">~120ms P95 Response</span></span>
                    </div>
                </div>
            </section>

            <!-- QUICKSTART SECTION -->
            <section id="quickstart" class="endpoint-card animated-section delay-3">
                <div class="endpoint-header">
                    <div class="endpoint-title">
                        <span class="endpoint-path">🚀 How to Use This API<span class="typing-dots"></span></span>
                    </div>
                    <p class="endpoint-desc">Integrate APIx data directly into your machine learning pipelines, backend services, or terminal using standard HTTP requests.</p>
                </div>
                <div class="endpoint-body">
                    <div>
                        <h3>Python (For ML & Data Science)</h3>
                        <p style="font-size: 15px; color: #475569; margin-bottom: 14px; font-weight: 500;">Fetch <span class="tooltip" data-tooltip="Supports up to 50,000 records per API call">paginated records</span> into a Pandas DataFrame for modeling.</p>
                        
                        <div class="code-block-wrapper">
                            <button class="copy-btn" onclick="copyCode(this)">
                                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg>
                                Copy
                            </button>
                            <div class="code-block">
<pre>import requests
import pandas as pd

url = "https://airfarex-api.onrender.com/api/fares/raw"
params = {"page": 1, "size": 50000, "hours_back": 24}
response = requests.get(url, params=params).json()

if response.get("status") == "ok":
    df = pd.DataFrame(response["data"])
    print(f"Loaded {len(df)} records!")
    print(df.head())
else:
    print("Error fetching data.")</pre>
                            </div>
                        </div>
                    </div>
                    
                    <div style="margin-top: 20px;">
                        <h3>cURL (For Terminal Testing)</h3>
                        <div class="code-block-wrapper">
                            <button class="copy-btn" onclick="copyCode(this)">
                                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg>
                                Copy
                            </button>
                            <div class="code-block">
<pre>curl -X GET "https://airfarex-api.onrender.com/api/fares/raw?page=1&size=50000&hours_back=24" \
     -H "Accept: application/json"</pre>
                            </div>
                        </div>
                    </div>
                </div>
            </section>

            <!-- 1. RAW ENDPOINT FOR ML -->
            <section id="endpoint-raw" class="endpoint-card animated-section delay-4">
                <div class="endpoint-header">
                    <div class="endpoint-title">
                        <span class="method-badge">GET</span>
                        <span class="endpoint-path">/api/fares/raw</span>
                    </div>
                    <p class="endpoint-desc">Retrieves flat, unaggregated ticket price records with limit/offset pagination. <span class="tooltip" data-tooltip="SQL IS NOT NULL constraints applied at query time">Non-operated</span> and NULL total fare records are filtered out automatically.</p>
                </div>
                <div class="endpoint-body">
                    <div>
                        <h3>Request Parameters</h3>
                        <table>
                            <thead>
                                <tr><th>Parameter</th><th>Type</th><th>Required</th><th>Description</th></tr>
                            </thead>
                            <tbody>
                                <tr>
                                    <td class="param-name">hours_back</td>
                                    <td class="param-type">integer</td>
                                    <td><span class="param-req req-false">Optional</span></td>
                                    <td>Lookback window in hours. Default: <code>24</code>. (Ignored if <code>date</code> is supplied).</td>
                                </tr>
                                <tr>
                                    <td class="param-name">date</td>
                                    <td class="param-type">string</td>
                                    <td><span class="param-req req-false">Optional</span></td>
                                    <td>Exact scrape calendar date in <span class="tooltip" data-tooltip="Example: 2026-10-25"><code>YYYY-MM-DD</code></span> format.</td>
                                </tr>
                                <tr>
                                    <td class="param-name">page</td>
                                    <td class="param-type">integer</td>
                                    <td><span class="param-req req-false">Optional</span></td>
                                    <td>Page number starting from <code>1</code>. Default: <code>1</code>.</td>
                                </tr>
                                <tr>
                                    <td class="param-name">size</td>
                                    <td class="param-type">integer</td>
                                    <td><span class="param-req req-false">Optional</span></td>
                                    <td>Number of records per page (max <code>50000</code>). Default: <code>50000</code>.</td>
                                </tr>
                            </tbody>
                        </table>
                    </div>

                    <div class="response-container">
                        <span class="code-header">Sample JSON Response</span>
                        <div class="code-block-wrapper">
                            <button class="copy-btn" onclick="copyCode(this)">
                                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg>
                                Copy
                            </button>
                            <div class="code-block">
<pre>{
  "status": "ok",
  "pagination": {
    "total_records": 145820,
    "page": 1,
    "size": 50000,
    "total_pages": 3,
    "has_next": true
  },
  "records_count": 50000,
  "data": [
    {
      "id": 1,
      "timestamp": "2026-10-25 14:10:02",
      "airline": "Air India Express",
      "flight_number": "IX-353",
      "route": "DEL-BOM",
      "advance_window_days": 7,
      "base_fare": 4650.0,
      "taxes_fees": 820.5,
      "total_fare": 5470.5,
      "ota_source": "MakeMyTrip",
      "departure_time": "14:30"
    }
  ]
}</pre>
                            </div>
                        </div>
                    </div>
                </div>
            </section>

            <!-- 2. COMPARE ENDPOINT -->
            <section id="endpoint-compare" class="endpoint-card animated-section delay-4">
                <div class="endpoint-header">
                    <div class="endpoint-title">
                        <span class="method-badge">GET</span>
                        <span class="endpoint-path">/api/fares/compare</span>
                    </div>
                    <p class="endpoint-desc">Identifies platform advantages by returning the absolute lowest fare, average price tier, and flight inventory counts strictly grouped by OTA for a requested route.</p>
                </div>
                <div class="endpoint-body">
                    <div>
                        <h3>Request Parameters</h3>
                        <table>
                            <thead>
                                <tr><th>Parameter</th><th>Type</th><th>Required</th><th>Description</th></tr>
                            </thead>
                            <tbody>
                                <tr>
                                    <td class="param-name">route</td>
                                    <td class="param-type">string</td>
                                    <td><span class="param-req req-true">Required</span></td>
                                    <td>Origin and destination pair in IATA format (e.g., <code>DEL-BOM</code>).</td>
                                </tr>
                                <tr>
                                    <td class="param-name">window</td>
                                    <td class="param-type">integer</td>
                                    <td><span class="param-req req-true">Required</span></td>
                                    <td>Advance purchase window in days (<code>1</code>, <code>7</code>, <code>15</code>, <code>30</code>, <code>45</code>).</td>
                                </tr>
                            </tbody>
                        </table>
                    </div>

                    <div class="response-container">
                        <span class="code-header">Sample JSON Response</span>
                        <div class="code-block-wrapper">
                            <button class="copy-btn" onclick="copyCode(this)">
                                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg>
                                Copy
                            </button>
                            <div class="code-block">
<pre>{
  "status": "ok",
  "route": "DEL-BOM",
  "window": 7,
  "comparisons": [
    {
      "ota_source": "MakeMyTrip",
      "absolute_lowest_fare": 4847.0,
      "average_fare": 5120.0,
      "inventory_count": 82
    },
    {
      "ota_source": "Air India Direct",
      "absolute_lowest_fare": 5050.0,
      "average_fare": 5300.0,
      "inventory_count": 14
    }
  ]
}</pre>
                            </div>
                        </div>
                    </div>
                </div>
            </section>

            <!-- 3. MATRIX ENDPOINT -->
            <section id="endpoint-matrix" class="endpoint-card animated-section delay-4">
                <div class="endpoint-header">
                    <div class="endpoint-title">
                        <span class="method-badge">GET</span>
                        <span class="endpoint-path">/api/fares/matrix</span>
                    </div>
                    <p class="endpoint-desc">Builds a 2D macroeconomic pricing grid, determining the "price floor" (minimum available fare) across all routes and advance booking windows.</p>
                </div>
                <div class="endpoint-body">
                    <div class="response-container">
                        <span class="code-header">Sample JSON Response</span>
                        <div class="code-block-wrapper">
                            <button class="copy-btn" onclick="copyCode(this)">
                                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg>
                                Copy
                            </button>
                            <div class="code-block">
<pre>{
  "status": "ok",
  "matrix": [
    {
      "route": "DEL-BOM",
      "window": 1,
      "cheapest_available_fare": 6450.0,
      "market_average_fare": 7450.0,
      "total_competitive_options": 142
    },
    {
      "route": "DEL-BOM",
      "window": 30,
      "cheapest_available_fare": 3200.0,
      "market_average_fare": 4100.0,
      "total_competitive_options": 165
    }
  ]
}</pre>
                            </div>
                        </div>
                    </div>
                </div>
            </section>
            
            <!-- 4. HEALTH ENDPOINT -->
            <section id="endpoint-health" class="endpoint-card animated-section delay-4">
                <div class="endpoint-header">
                    <div class="endpoint-title">
                        <span class="method-badge">GET</span>
                        <span class="endpoint-path">/health</span>
                    </div>
                    <p class="endpoint-desc">Lightweight ping endpoint designed specifically for <strong>UptimeRobot</strong> and CI/CD deployment checks. Verifies database connectivity instantly.</p>
                </div>
                <div class="endpoint-body">
                    <div class="response-container">
                        <span class="code-header">Sample JSON Response</span>
                        <div class="code-block-wrapper">
                            <button class="copy-btn" onclick="copyCode(this)">
                                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg>
                                Copy
                            </button>
                            <div class="code-block">
<pre>{
  "status": "operational",
  "database": "connected",
  "environment": "production"
}</pre>
                            </div>
                        </div>
                    </div>
                </div>
            </section>
        </main>
    </div>

    <!-- JavaScript for Interactions -->
    <script>
        // Remove Splash Screen on Load
        window.addEventListener('load', () => {
            setTimeout(() => {
                const splash = document.getElementById('splash-screen');
                splash.style.opacity = '0';
                splash.style.visibility = 'hidden';
            }, 2000); 
        });

        // Silently refresh live stats on cold start & every 5 minutes when tab is visible
        function refreshLiveStats() {
            fetch('/api/stats', { cache: 'no-store' })
                .then(r => r.json())
                .then(s => {
                    if (s.total_records && document.getElementById('stat-total')) {
                        document.getElementById('stat-total').textContent = s.total_records;
                    }
                    if (s.latest_date && document.getElementById('stat-date')) {
                        document.getElementById('stat-date').textContent = s.latest_date;
                    }
                    if (s.today_records && document.getElementById('stat-today')) {
                        document.getElementById('stat-today').textContent = s.today_records;
                    }
                })
                .catch(() => {});
        }
        if (document.getElementById('stat-total')?.textContent === 'Syncing...') {
            refreshLiveStats();
        }
        setInterval(() => {
            if (!document.hidden) refreshLiveStats();
        }, 300000);
        document.addEventListener('visibilitychange', () => {
            if (!document.hidden) refreshLiveStats();
        });

        // Copy Code Functionality
        function copyCode(button) {
            const preElement = button.nextElementSibling.querySelector('pre');
            const codeText = preElement.innerText || preElement.textContent;
            
            navigator.clipboard.writeText(codeText).then(() => {
                const originalHtml = button.innerHTML;
                button.innerHTML = '✅ Copied!';
                button.classList.add('copied');
                
                setTimeout(() => {
                    button.innerHTML = originalHtml;
                    button.classList.remove('copied');
                }, 2000);
            }).catch(err => {
                console.error('Failed to copy text: ', err);
            });
        }
    </script>
</body>
</html>
"""


@app.get("/api/stats", include_in_schema=False)
def get_stats():
    _, stats = get_shard_catalog(blocking=True)
    return JSONResponse(content=stats, headers={"Cache-Control": "no-store"})


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
@app.get("/docs", response_class=HTMLResponse, include_in_schema=False)
def get_documentation():
    _, stats = get_shard_catalog(blocking=False)

    if stats:
        latest_date_str = stats["latest_date"]
        total_str = stats["total_records"]
        today_str = stats["today_records"]
    else:
        latest_date_str = datetime.now(IST).strftime("%b %d, %Y")
        total_str = "Syncing..."
        today_str = "Syncing..."

    return (
        DOCUMENTATION_HTML
        .replace("{{LATEST_DATE}}", latest_date_str)
        .replace("{{TOTAL_RECORDS}}", total_str)
        .replace("{{TODAY_RECORDS}}", today_str)
    )


@app.get("/health", tags=["Monitoring"])
def health_check():
    """
    Lightweight endpoint for UptimeRobot/cron-job.org monitoring.
    Verifies active DB accessibility without attaching archive shards.
    """
    try:
        db_files = _discover_db_files()
        if not db_files:
            raise FileNotFoundError("No SQLite database file found.")
        with closing(_open_readonly_conn(db_files[0])) as conn:
            conn.execute("SELECT 1 FROM raw_fares LIMIT 1").fetchone()
        return {"status": "operational", "database": "connected", "environment": "production"}
    except Exception as e:
        return {"status": "degraded", "database": "disconnected", "error": str(e)}


@app.head("/health", include_in_schema=False)
def health_check_head():
    return Response(status_code=200)


@app.get("/api/fares/raw")
def get_raw_fares(
    hours_back: int = Query(24, description="Lookback window in hours (ignored if date is passed)"),
    date: Optional[str] = Query(None, description="Specific scrape date in YYYY-MM-DD format"),
    page: int = Query(1, ge=1, description="Page number starting from 1"),
    size: int = Query(50000, ge=1, le=50000, description="Records per page (max 50,000)"),
):
    min_bound = None
    max_exclusive = None

    if date:
        try:
            dt_obj = datetime.strptime(date.strip(), "%Y-%m-%d")
            start_ts = dt_obj.strftime("%Y-%m-%d")
            end_ts = (dt_obj + timedelta(days=1)).strftime("%Y-%m-%d")
            min_bound = start_ts
            max_exclusive = end_ts
            where_clause = "timestamp >= ? AND timestamp < ? AND total_fare IS NOT NULL"
            filter_params = (start_ts, end_ts)
        except ValueError:
            where_clause = "date(timestamp) = ? AND total_fare IS NOT NULL"
            filter_params = (date,)
    else:
        cutoff_ts = (datetime.now(IST) - timedelta(hours=hours_back)).strftime("%Y-%m-%d %H:%M:%S")
        min_bound = cutoff_ts
        where_clause = "timestamp >= ? AND total_fare IS NOT NULL"
        filter_params = (cutoff_ts,)

    db_paths = select_matching_shards(min_ts_bound=min_bound, max_ts_exclusive=max_exclusive)

    if not db_paths:
        return JSONResponse(
            content={
                "status": "ok",
                "pagination": {
                    "total_records": 0,
                    "page": page,
                    "size": size,
                    "total_pages": 1,
                    "has_next": False,
                },
                "records_count": 0,
                "data": [],
            }
        )

    # Count sequentially per shard (NEVER attaches >1 DB at a time; zero 10-DB limit)
    shard_counts: list[tuple[str, int]] = []
    total_records = 0
    for db_path in db_paths:
        try:
            with closing(_open_readonly_conn(db_path)) as conn:
                cnt = int(
                    conn.execute(
                        f"SELECT COUNT(*) FROM raw_fares WHERE {where_clause}",
                        filter_params,
                    ).fetchone()[0]
                    or 0
                )
            if cnt > 0:
                shard_counts.append((db_path, cnt))
                total_records += cnt
        except sqlite3.Error:
            continue

    total_pages = math.ceil(total_records / size) if total_records > 0 else 1
    offset = (page - 1) * size
    expected_count = max(0, min(size, total_records - offset))

    pagination = {
        "total_records": total_records,
        "page": page,
        "size": size,
        "total_pages": total_pages,
        "has_next": page < total_pages,
    }

    if expected_count == 0:
        return JSONResponse(
            content={
                "status": "ok",
                "pagination": pagination,
                "records_count": 0,
                "data": [],
            }
        )

    # Pre-compute exact (db_path, shard_offset, shard_limit) slice plan across chronological shards
    slice_plan: list[tuple[str, int, int]] = []
    skip_remaining = offset
    take_remaining = expected_count
    for db_path, cnt in shard_counts:
        if take_remaining <= 0:
            break
        if skip_remaining >= cnt:
            skip_remaining -= cnt
            continue
        take_here = min(cnt - skip_remaining, take_remaining)
        slice_plan.append((db_path, skip_remaining, take_here))
        skip_remaining = 0
        take_remaining -= take_here

    def stream_raw_json():
        header = (
            '{"status":"ok","pagination":'
            + json.dumps(pagination, separators=(",", ":"))
            + f',"records_count":{expected_count},"data":['
        )
        yield header.encode("utf-8")

        sql = f"""
            SELECT id, timestamp, airline, flight_no as flight_number, route,
                   advance_window_days, base_fare, taxes_fees, total_fare,
                   ota_source, departure_time
            FROM raw_fares
            WHERE {where_clause}
            ORDER BY timestamp ASC, id ASC
            LIMIT ? OFFSET ?
        """

        first_item = True
        for db_path, shard_offset, shard_limit in slice_plan:
            with closing(_open_readonly_conn(db_path)) as s_conn:
                cur = s_conn.execute(sql, filter_params + (shard_limit, shard_offset))
                while True:
                    batch = cur.fetchmany(STREAM_BATCH_SIZE)
                    if not batch:
                        break
                    parts = []
                    for row in batch:
                        serialized = json.dumps(
                            dict(zip(RAW_FARES_COLUMNS, row)),
                            separators=(",", ":"),
                        )
                        if first_item:
                            parts.append(serialized)
                            first_item = False
                        else:
                            parts.append("," + serialized)
                    yield "".join(parts).encode("utf-8")

        yield b"]}"

    return StreamingResponse(stream_raw_json(), media_type="application/json")


@app.get("/api/fares/compare")
def compare_fares(
    route: str = Query(..., example="DEL-BOM"),
    window: int = Query(..., example=7),
):
    cutoff_ts = (datetime.now(IST) - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    db_paths = select_matching_shards(min_ts_bound=cutoff_ts)

    merged: dict[str, dict] = {}
    q = """SELECT ota_source, MIN(total_fare), SUM(total_fare), COUNT(total_fare)
           FROM raw_fares
           WHERE route = ? AND advance_window_days = ?
           AND timestamp >= ?
           AND total_fare IS NOT NULL
           GROUP BY ota_source"""

    for db_path in db_paths:
        try:
            with closing(_open_readonly_conn(db_path)) as conn:
                for src, min_f, sum_f, cnt in conn.execute(q, (route, window, cutoff_ts)).fetchall():
                    if not cnt:
                        continue
                    if src not in merged:
                        merged[src] = {"min": float(min_f), "sum": float(sum_f), "cnt": int(cnt)}
                    else:
                        merged[src]["min"] = min(merged[src]["min"], float(min_f))
                        merged[src]["sum"] += float(sum_f)
                        merged[src]["cnt"] += int(cnt)
        except sqlite3.Error:
            continue

    comparisons = sorted(
        [
            {
                "ota_source": src,
                "absolute_lowest_fare": round(v["min"], 2),
                "average_fare": round(v["sum"] / v["cnt"], 2),
                "inventory_count": v["cnt"],
            }
            for src, v in merged.items()
        ],
        key=lambda x: x["absolute_lowest_fare"],
    )
    return {
        "status": "ok",
        "route": route,
        "window": window,
        "comparisons": comparisons,
    }


@app.get("/api/fares/matrix")
def fare_matrix():
    cutoff_ts = (datetime.now(IST) - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    db_paths = select_matching_shards(min_ts_bound=cutoff_ts)

    merged: dict[tuple[str, int], dict] = {}
    q = """SELECT route, advance_window_days, MIN(total_fare), SUM(total_fare), COUNT(total_fare)
           FROM raw_fares
           WHERE timestamp >= ?
           AND total_fare IS NOT NULL
           GROUP BY route, advance_window_days"""

    for db_path in db_paths:
        try:
            with closing(_open_readonly_conn(db_path)) as conn:
                for rt, win, min_f, sum_f, cnt in conn.execute(q, (cutoff_ts,)).fetchall():
                    if not cnt:
                        continue
                    key = (str(rt), int(win))
                    if key not in merged:
                        merged[key] = {"min": float(min_f), "sum": float(sum_f), "cnt": int(cnt)}
                    else:
                        merged[key]["min"] = min(merged[key]["min"], float(min_f))
                        merged[key]["sum"] += float(sum_f)
                        merged[key]["cnt"] += int(cnt)
        except sqlite3.Error:
            continue

    matrix = [
        {
            "route": rt,
            "window": win,
            "cheapest_available_fare": round(v["min"], 2),
            "market_average_fare": round(v["sum"] / v["cnt"], 2),
            "total_competitive_options": v["cnt"],
        }
        for (rt, win), v in sorted(merged.items())
    ]
    return {
        "status": "ok",
        "matrix": matrix,
    }
