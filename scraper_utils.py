"""
Shared database, hygiene, dynamic-wait, anti-crash, and cooperative-scheduler
utilities for all AirFareX / SIH26 scrapers.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
import random
import re
import shutil
import sqlite3
import sys
import threading
import time

DB_PATH = "airfare_index.db"
IST = timezone(timedelta(hours=5, minutes=30))

# Cross-platform Select-All shortcut (Command+A on macOS Chrome, Control+A on Windows/Linux)
SELECT_ALL_KEY = "Meta+A" if sys.platform == "darwin" else "Control+A"

TOP_20_ROUTES = [
    "DEL-BOM", "BOM-DEL", "DEL-BLR", "BLR-DEL",
    "BOM-BLR", "BLR-BOM", "DEL-HYD", "HYD-DEL",
    "DEL-CCU", "CCU-DEL", "DEL-GOI", "BOM-GOI",
    "DEL-MAA", "MAA-DEL", "BOM-MAA", "MAA-BOM",
    "BLR-HYD", "HYD-BLR", "DEL-AMD", "AMD-DEL",
]
ADVANCE_WINDOWS = [1, 7, 15, 30, 45]

# Standardized cooperative-scheduler exit codes
EXIT_OK = 0
EXIT_COOLDOWN = 42  # Rate-limit / circuit-breaker triggered; yield slot during cooldown
EXIT_YIELDED = 43   # Voluntarily yielded between slots at orchestrator's request

ALT_AIRPORT_CODES = frozenset({"NMI", "HDO", "GOX"})
ALT_AIRPORT_NAMES = ("navi mumbai", "hindon", "ghaziabad", "mopa")

CARRIER_PREFIX_MAP = {
    "6E": "IndiGo",
    "AI": "Air India",
    "IX": "Air India Express",
    "I5": "Air India Express",
    "QP": "Akasa Air",
    "SG": "SpiceJet",
    "UK": "Air India",
    "9I": "Alliance Air",
    "S5": "Star Air",
    "IC": "Fly91",
}

KNOWN_CARRIER_PREFIXES_REGEX = r"(?:6E|AI|IX|I5|QP|SG|UK|9I|S5|IC)"
PRICE_REGEX = re.compile(r"(?:₹|Rs\.?|INR)\s*([\d,]+(?:\.\d{1,2})?)", re.IGNORECASE)

_winerror6_installed = False
_log_file_handle = None


class _TeeStream:
    """Mirrors writes to both original stdout/stderr and an optional log file."""

    def __init__(self, primary, secondary):
        self._primary = primary
        self._secondary = secondary

    def write(self, data):
        try:
            self._primary.write(data)
        except Exception:
            pass
        try:
            self._secondary.write(data)
        except Exception:
            pass
        return len(data)

    def flush(self):
        try:
            self._primary.flush()
        except Exception:
            pass
        try:
            self._secondary.flush()
        except Exception:
            pass

    def isatty(self):
        return getattr(self._primary, "isatty", lambda: False)()


def setup_scraper_logging() -> None:
    """
    If PIPELINE_LOG_FILE is provided by the orchestrator, mirrors stdout/stderr
    to that file so crashes in Windows console tabs are never lost.
    """
    global _log_file_handle
    log_path = os.environ.get("PIPELINE_LOG_FILE", "").strip()
    if not log_path or _log_file_handle is not None:
        return
    try:
        parent = os.path.dirname(log_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        _log_file_handle = open(log_path, "a", encoding="utf-8", buffering=1)
        sys.stdout = _TeeStream(sys.stdout, _log_file_handle)
        sys.stderr = _TeeStream(sys.stderr, _log_file_handle)
    except Exception:
        pass


def install_winerror6_hooks() -> None:
    """Suppresses harmless Windows handle-already-closed (WinError 6) teardown noise."""
    global _winerror6_installed
    if _winerror6_installed or os.name != "nt":
        return
    _winerror6_installed = True

    orig_thread_hook = threading.excepthook
    def _thread_hook(args):
        if issubclass(args.exc_type, OSError) and getattr(args.exc_value, "winerror", None) == 6:
            return
        orig_thread_hook(args)
    threading.excepthook = _thread_hook

    orig_sys_hook = sys.excepthook
    def _sys_hook(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, OSError) and getattr(exc_value, "winerror", None) == 6:
            return
        orig_sys_hook(exc_type, exc_value, exc_tb)
    sys.excepthook = _sys_hook

    if hasattr(sys, "unraisablehook"):
        orig_unraisable = sys.unraisablehook
        def _unraisable_hook(unraisable):
            if (
                unraisable.exc_type is not None
                and issubclass(unraisable.exc_type, OSError)
                and getattr(unraisable.exc_value, "winerror", None) == 6
            ):
                return
            orig_unraisable(unraisable)
        sys.unraisablehook = _unraisable_hook


def get_ist_now() -> datetime:
    return datetime.now(IST)


def get_ist_today_str() -> str:
    return os.environ.get("TARGET_DATE_IST", "").strip() or get_ist_now().strftime("%Y-%m-%d")


def _day_bounds(date_str: str) -> tuple[str, str]:
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    return date_str, (dt + timedelta(days=1)).strftime("%Y-%m-%d")


def connect_db(db_path: str = DB_PATH, timeout: int = 30) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=timeout)
    conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)};")
    return conn


def ensure_raw_fares_table(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS raw_fares (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp DATETIME DEFAULT (datetime('now', '+5 hours', '+30 minutes')),
            airline TEXT,
            route TEXT,
            advance_window_days INTEGER,
            base_fare REAL,
            taxes_fees REAL,
            total_fare REAL,
            ota_source TEXT,
            departure_time TEXT,
            flight_no TEXT
        )
    """)


def is_already_scraped(
    route: str,
    window: int,
    source: str,
    require_non_null: bool = False,
    db_path: str = DB_PATH,
) -> bool:
    """Checks if (route, window, source) is already captured for today IST (uses index-friendly range)."""
    if os.environ.get("FORCE_RESCRAPE") == "1":
        return False
    if not os.path.exists(db_path):
        return False

    start_ts, end_ts = _day_bounds(get_ist_today_str())
    non_null_sql = "AND total_fare IS NOT NULL" if require_non_null else ""
    try:
        with closing(connect_db(db_path)) as conn:
            row = conn.execute(
                f"""
                SELECT 1
                FROM raw_fares
                WHERE route = ?
                  AND advance_window_days = ?
                  AND ota_source = ?
                  AND timestamp >= ?
                  AND timestamp < ?
                  {non_null_sql}
                LIMIT 1
                """,
                (route, int(window), source, start_ts, end_ts),
            ).fetchone()
            return row is not None
    except sqlite3.OperationalError:
        return False


def has_any_pending_slots(
    source: str,
    routes: list[str] = TOP_20_ROUTES,
    windows: list[int] = ADVANCE_WINDOWS,
    require_non_null: bool = False,
    exclude_routes: set[str] | None = None,
    db_path: str = DB_PATH,
) -> bool:
    """Returns True if at least one (route, window) slot still needs scraping today."""
    if os.environ.get("FORCE_RESCRAPE") == "1":
        return True
    excluded = exclude_routes or set()
    for route in routes:
        if route in excluded:
            continue
        for win in windows:
            if not is_already_scraped(route, win, source, require_non_null=require_non_null, db_path=db_path):
                return True
    return False


def _run_write_with_retry(write_fn, db_path: str = DB_PATH, retries: int = 5) -> None:
    """Retries SQLite writes cleanly if another concurrent scraper holds a brief lock."""
    last_err = None
    for attempt in range(retries):
        try:
            with closing(connect_db(db_path, timeout=30)) as conn:
                ensure_raw_fares_table(conn)
                write_fn(conn)
                conn.commit()
                return
        except sqlite3.OperationalError as e:
            last_err = e
            if "locked" in str(e).lower() and attempt < retries - 1:
                time.sleep(1.0 + attempt * 0.8)
                continue
            raise
    if last_err:
        raise last_err


def save_fare_rows(rows: list[tuple], db_path: str = DB_PATH) -> None:
    """
    Inserts fare tuples:
    (airline, route, advance_window_days, base_fare, taxes_fees, total_fare,
     ota_source, departure_time, flight_no)
    """
    if not rows:
        return

    def _insert(conn):
        conn.executemany(
            """
            INSERT INTO raw_fares (
                timestamp, airline, route, advance_window_days,
                base_fare, taxes_fees, total_fare, ota_source,
                departure_time, flight_no
            )
            VALUES (datetime('now', '+5 hours', '+30 minutes'), ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )

    _run_write_with_retry(_insert, db_path=db_path)


def save_null_slot(
    airline: str,
    route: str,
    window: int,
    source: str,
    departure_time: str | None = None,
    db_path: str = DB_PATH,
) -> None:
    """Logs a confirmed no-flights slot with NULL fares."""
    def _insert(conn):
        conn.execute(
            """
            INSERT INTO raw_fares (
                timestamp, airline, route, advance_window_days,
                base_fare, taxes_fees, total_fare, ota_source,
                departure_time, flight_no
            )
            VALUES (datetime('now', '+5 hours', '+30 minutes'), ?, ?, ?, NULL, NULL, NULL, ?, ?, NULL)
            """,
            (airline, route, int(window), source, departure_time),
        )

    _run_write_with_retry(_insert, db_path=db_path)


def is_orchestrator_managed() -> bool:
    return os.environ.get("ORCHESTRATOR_MANAGED") == "1"


def should_yield() -> bool:
    """
    Checks whether the orchestrator requested a clean between-slot yield
    so a cooled-down higher-priority scraper can take this browser slot.
    Always call ONLY between slots (after DB commit).
    """
    yield_file = os.environ.get("YIELD_SIGNAL_FILE", "").strip()
    return bool(yield_file and os.path.exists(yield_file))


def write_pipeline_status(
    state: str,
    cooldown_seconds: int = 0,
    reason: str = "",
    slots_scraped: int = 0,
) -> None:
    """Writes structured status JSON for the orchestrator (no-op when running standalone)."""
    status_file = os.environ.get("PIPELINE_STATUS_FILE", "").strip()
    if not status_file:
        return
    payload = {
        "state": state,
        "cooldown_seconds": int(cooldown_seconds),
        "reason": reason,
        "slots_scraped": int(slots_scraped),
        "updated_at_ist": get_ist_now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        parent = os.path.dirname(status_file)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = status_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        os.replace(tmp, status_file)
    except Exception:
        pass


def reset_profile_directory(profile_dir: str, label: str = "browser") -> None:
    """Deletes a Chromium profile folder with retries for Windows file locks."""
    if not os.path.exists(profile_dir):
        return
    for _ in range(3):
        try:
            shutil.rmtree(profile_dir)
            print(f"🗑️ Reset {label} browser profile for a clean fingerprint.", flush=True)
            return
        except Exception:
            time.sleep(1.5)
    shutil.rmtree(profile_dir, ignore_errors=True)
    print(f"🗑️ Cleared {label} browser profile (best-effort cleanup).", flush=True)


def has_alternate_airport(raw_text: str, origin: str, dest: str) -> bool:
    """Returns True if card text references an excluded alternate airport (NMI, HDO, GOX)."""
    if not raw_text:
        return False
    upper_txt = raw_text.upper()
    lower_txt = raw_text.lower()
    disallowed_codes = ALT_AIRPORT_CODES - {origin.upper(), dest.upper()}
    for code in disallowed_codes:
        if re.search(rf"\b{code}\b", upper_txt):
            return True
    if origin.upper() != "NMI" and dest.upper() != "NMI" and "navi mumbai" in lower_txt:
        return True
    if origin.upper() != "HDO" and dest.upper() != "HDO" and ("hindon" in lower_txt or "ghaziabad" in lower_txt):
        return True
    if origin.upper() != "GOX" and dest.upper() != "GOX" and "mopa" in lower_txt:
        return True
    return False


def matches_strict_route(raw_text: str, origin: str, dest: str, max_chars: int = 500) -> bool:
    """Verifies card text matches origin -> dest and contains no alternate airport codes."""
    if not raw_text:
        return False
    snippet = raw_text[:max_chars] if max_chars else raw_text
    if has_alternate_airport(snippet, origin, dest):
        return False
    upper_txt = snippet.upper()
    orig_match = re.search(rf"\b{re.escape(origin.upper())}\b", upper_txt)
    dest_match = re.search(rf"\b{re.escape(dest.upper())}\b", upper_txt)
    return bool(orig_match and dest_match and orig_match.start() < dest_match.start())


def parse_inr_prices(text: str, min_fare: float = 1500.0, max_fare: float = 75000.0) -> list[float]:
    """
    Safely extracts INR fares using (?:₹|Rs\\.?|INR) instead of broken [₹|Rs] character classes.
    """
    if not text:
        return []
    prices = []
    for match in PRICE_REGEX.finditer(text):
        try:
            val = float(match.group(1).replace(",", ""))
            if min_fare < val < max_fare:
                prices.append(val)
        except ValueError:
            continue
    return prices


def infer_airline_from_flight_no(flight_no: str, fallback: str = "") -> str:
    """Maps a normalized flight number prefix (e.g. '6E-101') to its canonical airline name."""
    if not flight_no:
        return fallback
    m = re.match(r"^([A-Z0-9]{2})[-\s]?\d{2,5}", flight_no.strip().upper())
    if m and m.group(1) in CARRIER_PREFIX_MAP:
        return CARRIER_PREFIX_MAP[m.group(1)]
    return fallback


def human_settle(page=None, min_ms: int = 180, max_ms: int = 420) -> None:
    """Brief randomized settle pause so fast dynamic interactions still look natural to WAFs."""
    delay_ms = random.randint(min_ms, max_ms) if max_ms > min_ms else min_ms
    if page is not None:
        try:
            page.wait_for_timeout(delay_ms)
            return
        except Exception:
            pass
    time.sleep(delay_ms / 1000.0)


def wait_until_condition(
    page,
    predicate_fn,
    timeout_ms: int = 15000,
    poll_ms: int = 200,
) -> bool:
    """
    Dynamically polls predicate_fn() until it returns truthy or timeout_ms expires.
    Resolves immediately once the UI is ready instead of burning fixed sleeps.
    """
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        try:
            if predicate_fn():
                return True
        except Exception:
            pass
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            break
        step = min(poll_ms, remaining_ms)
        if page is not None:
            try:
                page.wait_for_timeout(step)
                continue
            except Exception:
                pass
        time.sleep(step / 1000.0)
    return False


def wait_for_any_selector(
    page,
    selectors: list[str] | tuple[str, ...],
    timeout_ms: int = 15000,
    poll_ms: int = 200,
    require_visible: bool = True,
) -> str | None:
    """
    Dynamically waits until ANY CSS selector in `selectors` is present (and optionally visible).
    Returns the first matched selector immediately, or None on timeout.
    """
    matched = {"selector": None}

    def _check():
        for sel in selectors:
            try:
                loc = page.locator(sel)
                if loc.count() > 0:
                    if not require_visible or loc.first.is_visible():
                        matched["selector"] = sel
                        return True
            except Exception:
                continue
        return False

    wait_until_condition(page, _check, timeout_ms=timeout_ms, poll_ms=poll_ms)
    return matched["selector"]


def dismiss_optional_element(
    page,
    selector_or_locator,
    timeout_ms: int = 1500,
    force: bool = False,
) -> bool:
    """
    Clicks an optional modal/cookie button only if it becomes visible within timeout_ms.
    Returns True if dismissed, False otherwise (never wastes long timeouts if absent).
    """
    try:
        loc = (
            page.locator(selector_or_locator).first
            if isinstance(selector_or_locator, str)
            else selector_or_locator.first
        )
        loc.wait_for(state="visible", timeout=timeout_ms)
        loc.click(force=force, timeout=timeout_ms)
        return True
    except Exception:
        return False