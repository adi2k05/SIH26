import os
import platform
import random
import re
import subprocess
import sys
import time
import traceback
from datetime import datetime, timedelta

import undetected_chromedriver as uc
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from scraper_utils import (
    ADVANCE_WINDOWS,
    EXIT_COOLDOWN,
    EXIT_OK,
    EXIT_YIELDED,
    IST,
    KNOWN_CARRIER_PREFIXES_REGEX,
    TOP_20_ROUTES,
    has_alternate_airport,
    has_any_pending_slots,
    human_settle,
    infer_airline_from_flight_no,
    install_winerror6_hooks,
    is_already_scraped,
    is_orchestrator_managed,
    parse_inr_prices,
    reset_profile_directory,
    save_fare_rows,
    save_null_slot,
    setup_scraper_logging,
    should_yield,
    wait_until_condition,
    write_pipeline_status,
)

SOURCE_NAME = "MakeMyTrip"
CONSECUTIVE_BLOCK_THRESHOLD = 2

# MMT serves ~20-25 slots per bucket; a 10m wait only recovers 2-3 slots, while 30-35m+ refills the bucket.
# Once >=15 slots have been scraped in a run, a single blocked slot triggers an immediate 35m yield
# so the browser slot is handed to another scraper while MMT's bucket fully refills.
MMT_BUCKET_SOFT_THRESHOLD = 15
MANAGED_BURST_SLOTS = int(os.environ.get("MMT_BURST_LIMIT", "0"))  # 0 = adaptive (run until bucket wall)
MMT_BACKOFF_SCHEDULE_SECONDS = (35 * 60, 45 * 60, 60 * 60)

CARD_SELECTOR = ".listingCard, .listingCardWrap, div[class*='listingCard']"
CARRIER_FLIGHT_RE = re.compile(rf"\b({KNOWN_CARRIER_PREFIXES_REGEX})[-\s]?(\d{{2,4}})\b", re.IGNORECASE)

CITY_MAP = {
    "DEL": ("delhi", "new delhi"),
    "BOM": ("mumbai",),
    "BLR": ("bengaluru", "bangalore"),
    "HYD": ("hyderabad",),
    "CCU": ("kolkata", "calcutta"),
    "GOI": ("goa", "dabolim"),
    "MAA": ("chennai",),
    "AMD": ("ahmedabad",),
}

HTTP2_ERROR_MARKERS = (
    "err_http2_protocol_error",
    "err_connection_reset",
    "err_connection_closed",
    "err_connection_refused",
    "err_connection_timed_out",
    "err_empty_response",
    "err_ssl_protocol_error",
    "err_timed_out",
    "this site can't be reached",
    "this site can\u2019t be reached",
    "might be temporarily down",
)

BLOCK_PHRASES = (
    "network problem",
    "unable to connect to our systems",
    "site unavailable",
    "service unavailable",
    "temporarily unavailable",
    "access denied",
    "too many requests",
) + HTTP2_ERROR_MARKERS


class WafBlockException(Exception):
    """Explicit exception for MakeMyTrip / Akamai blocks (including ERR_HTTP2_PROTOCOL_ERROR)."""

    def __init__(self, message: str, is_http2: bool = False):
        super().__init__(message)
        self.is_http2 = is_http2

NO_FLIGHTS_PHRASES = (
    "no flights found",
    "no flights available",
    "we couldn't find any flights",
    "no direct or connecting flights",
)


def detect_local_chrome_major_version() -> int | None:
    """
    Detects the locally installed Google Chrome major version (Windows, macOS, Linux)
    so undetected_chromedriver automatically stays aligned across silent Chrome updates.
    """
    env_override = os.environ.get("CHROME_VERSION_MAIN", "").strip()
    if env_override.isdigit():
        return int(env_override)

    sys_name = platform.system()
    if sys_name == "Windows":
        try:
            import winreg

            reg_paths = [
                (winreg.HKEY_CURRENT_USER, r"Software\Google\Chrome\BLBeacon"),
                (winreg.HKEY_LOCAL_MACHINE, r"Software\Google\Chrome\BLBeacon"),
                (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Google\Chrome\BLBeacon"),
            ]
            for hive, subkey in reg_paths:
                try:
                    with winreg.OpenKey(hive, subkey) as key:
                        ver, _ = winreg.QueryValueEx(key, "version")
                        m = re.match(r"^(\d+)\.", str(ver).strip())
                        if m:
                            return int(m.group(1))
                except OSError:
                    continue
        except Exception:
            pass

        try:
            ps_cmd = (
                "$p = @("
                "'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',"
                "'C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe',"
                "\"$env:LOCALAPPDATA\\Google\\Chrome\\Application\\chrome.exe\""
                ") | Where-Object { Test-Path $_ } | Select-Object -First 1; "
                "if ($p) { (Get-Item $p).VersionInfo.ProductVersion }"
            )
            out = subprocess.check_output(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=8,
            ).strip()
            m = re.match(r"^(\d+)\.", out)
            if m:
                return int(m.group(1))
        except Exception:
            pass

    elif sys_name == "Darwin":
        candidates = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            os.path.expanduser("~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        ]
        for exe in candidates:
            if os.path.exists(exe):
                try:
                    out = subprocess.check_output([exe, "--version"], stderr=subprocess.DEVNULL, text=True, timeout=6)
                    m = re.search(r"(\d+)\.\d+\.\d+", out)
                    if m:
                        return int(m.group(1))
                except Exception:
                    continue
    else:
        for exe in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
            try:
                out = subprocess.check_output([exe, "--version"], stderr=subprocess.DEVNULL, text=True, timeout=6)
                m = re.search(r"(\d+)\.\d+\.\d+", out)
                if m:
                    return int(m.group(1))
            except Exception:
                continue

    return None


def parse_chrome_major_from_error(err_msg: str) -> int | None:
    """Extracts browser major version from Selenium's SessionNotCreatedException mismatch message."""
    if not err_msg:
        return None
    for pattern in (
        r"Current browser version is\s+(\d+)\.",
        r"Chrome version\s+(\d+)",
    ):
        m = re.search(pattern, err_msg, flags=re.IGNORECASE)
        if m:
            return int(m.group(1))
    return None


def dismiss_overlays(driver) -> None:
    try:
        driver.execute_script("""
            let modals = document.querySelectorAll(
                'div[data-cy="outsideModal"], .imageSliderModal, .loginModal, .overlay, .commonModal__close'
            );
            modals.forEach(m => m.remove());
            document.body.style.overflow = 'auto';
        """)
    except Exception:
        pass


def get_body_text(driver) -> str:
    try:
        return driver.execute_script("return document.body ? document.body.innerText : '';") or ""
    except Exception:
        try:
            return driver.find_element(By.TAG_NAME, "body").text or ""
        except Exception:
            return ""


def get_block_reason(driver) -> tuple[str | None, bool]:
    """
    Detects both MMT in-page WAF blocks AND Chrome interstitial network errors
    (chrome-error://chromewebdata/, ERR_HTTP2_PROTOCOL_ERROR, This site can't be reached).
    Returns (reason_str_or_None, is_http2_network_block).
    """
    try:
        cur_url = (driver.current_url or "").lower()
    except Exception:
        cur_url = ""

    lower = get_body_text(driver).lower()
    for marker in HTTP2_ERROR_MARKERS:
        if marker in lower:
            return f"Akamai/Chrome network block ({marker.upper()})", True

    if cur_url.startswith("chrome-error://"):
        return "Akamai/Chrome error page (chrome-error://)", True

    for phrase in BLOCK_PHRASES:
        if phrase in lower:
            return f"MMT WAF block ({phrase})", False

    return None, False


def check_for_block(driver) -> bool:
    reason, _ = get_block_reason(driver)
    return reason is not None


def is_http2_or_waf_exception(exc: Exception) -> tuple[bool, bool]:
    """Returns (is_waf_block, is_http2_hard_block) for any raised exception."""
    if isinstance(exc, WafBlockException):
        return True, exc.is_http2
    msg = str(exc).lower()
    if any(m in msg for m in HTTP2_ERROR_MARKERS) or "http2" in msg or "net::err_" in msg:
        return True, True
    if any(tok in msg for tok in ("network problem", "waf block", "unavailable", "access denied", "chrome-error://")):
        return True, False
    return False, False


def safe_driver_get(driver, url: str) -> None:
    """Navigates to url and immediately raises WafBlockException on ERR_HTTP2_PROTOCOL_ERROR."""
    try:
        driver.get(url)
    except Exception as exc:
        if is_dead_session_error(exc):
            raise
        is_waf, is_http2 = is_http2_or_waf_exception(exc)
        if is_waf:
            first_line = str(exc).splitlines()[0] if str(exc) else repr(exc)
            raise WafBlockException(f"Navigation blocked: {first_line}", is_http2=is_http2) from exc
        raise

    reason, is_http2 = get_block_reason(driver)
    if reason:
        raise WafBlockException(reason, is_http2=is_http2)


def is_no_flights_page(driver) -> bool:
    lower = get_body_text(driver).lower()
    if any(p in lower for p in BLOCK_PHRASES):
        return False
    return any(p in lower for p in NO_FLIGHTS_PHRASES)


def clear_browser_data(driver) -> None:
    try:
        driver.execute_cdp_cmd("Network.clearBrowserCookies", {})
        driver.execute_cdp_cmd("Network.clearBrowserCache", {})
        driver.execute_cdp_cmd(
            "Storage.clearDataForOrigin",
            {"origin": "https://www.makemytrip.com", "storageTypes": "all"},
        )
        print("🧹 CDP: Cleared poisoned browser session storage and Akamai cookies.", flush=True)
    except Exception:
        pass


def kill_stale_mmt_chrome(profile_folder_name: str = "mmt_browser_profile") -> None:
    """Kills ONLY Chrome processes locked onto mmt_browser_profile (Windows + macOS/Linux safe)."""
    try:
        if os.name == "nt":
            ps_cmd = (
                f"Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
                f"Where-Object {{ $_.CommandLine -like '*{profile_folder_name}*' }} | "
                f"ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
        else:
            subprocess.run(
                ["pkill", "-9", "-f", profile_folder_name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
    except Exception:
        pass


def force_close_mmt_driver(driver) -> None:
    """Closes MMT's Chrome + chromedriver cleanly and force-kills only its PID tree if stuck."""
    if not driver:
        return

    browser_pid = getattr(driver, "browser_pid", None)
    service_pid = None
    try:
        if getattr(driver, "service", None) and getattr(driver.service, "process", None):
            service_pid = driver.service.process.pid
    except Exception:
        pass

    try:
        clear_browser_data(driver)
    except Exception:
        pass

    try:
        driver.quit()
    except Exception:
        pass

    time.sleep(1.5)

    for pid in (browser_pid, service_pid):
        if not pid:
            continue
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                )
            else:
                os.kill(pid, 9)
        except Exception:
            pass


def _build_mmt_options(user_data_dir: str):
    options = uc.ChromeOptions()
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("--start-maximized")
    options.add_argument("--window-size=1920,1080")
    options.add_argument(f"--user-data-dir={user_data_dir}")
    options.add_argument("--disable-background-timer-throttling")
    options.add_argument("--disable-backgrounding-occluded-windows")
    options.add_argument("--disable-renderer-backgrounding")
    return options


def launch_mmt_driver(user_data_dir: str):
    """
    Clears any stale MMT profile lock and launches a version-resilient uc.Chrome session.
    Automatically pins version_main to the locally installed Chrome major version and
    self-heals if Chrome auto-updated and caused a ChromeDriver version mismatch.
    """
    kill_stale_mmt_chrome(os.path.basename(user_data_dir))
    time.sleep(0.8)

    detected_major = detect_local_chrome_major_version()
    if detected_major:
        print(f"🧭 [MMT] Detected local Chrome v{detected_major}. Matching ChromeDriver automatically...", flush=True)

    kwargs = {"use_subprocess": True}
    if detected_major:
        kwargs["version_main"] = detected_major

    try:
        driver = uc.Chrome(options=_build_mmt_options(user_data_dir), **kwargs)
        return driver, WebDriverWait(driver, 30)
    except Exception as exc:
        mismatch_major = parse_chrome_major_from_error(str(exc))
        if mismatch_major and mismatch_major != detected_major:
            print(
                f"🔄 [MMT] ChromeDriver version mismatch detected. Auto-retrying with version_main={mismatch_major}...",
                flush=True,
            )
            kill_stale_mmt_chrome(os.path.basename(user_data_dir))
            time.sleep(1.0)
            driver = uc.Chrome(
                options=_build_mmt_options(user_data_dir),
                use_subprocess=True,
                version_main=mismatch_major,
            )
            return driver, WebDriverWait(driver, 30)
        raise


def is_dead_session_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    dead_markers = (
        "invalid session id",
        "no such window",
        "chrome not reachable",
        "disconnected",
        "session deleted",
        "target window already closed",
    )
    return any(m in msg for m in dead_markers)


def wait_for_selector_js(driver, css_selector: str, timeout_s: float = 10.0, poll_s: float = 0.2) -> bool:
    return wait_until_condition(
        None,
        lambda: bool(
            driver.execute_script(
                "let el = document.querySelector(arguments[0]); return !!(el && el.offsetParent !== null);",
                css_selector,
            )
        ),
        timeout_ms=int(timeout_s * 1000),
        poll_ms=int(poll_s * 1000),
    )


def perform_ui_warmup(driver, wait, origin: str, dest: str, target_date: datetime) -> None:
    print("Performing UI Warmup (Bypassing Network Block)...", flush=True)
    safe_driver_get(driver, "https://www.makemytrip.com/")

    wait_until_condition(
        None,
        lambda: check_for_block(driver) or bool(
            driver.execute_script(
                "return !!(document.querySelector('label[for=\"fromCity\"]') || "
                "document.querySelector('span[data-cy=\"closeModal\"], .commonModal__close'));"
            )
        ),
        timeout_ms=15000,
        poll_ms=200,
    )
    human_settle(None, 250, 450)

    block_reason, is_http2 = get_block_reason(driver)
    if block_reason:
        raise WafBlockException(f"{block_reason} on homepage warmup", is_http2=is_http2)

    modal_deadline = time.monotonic() + 3.0
    while time.monotonic() < modal_deadline:
        try:
            close_btn = driver.find_element(By.CSS_SELECTOR, 'span[data-cy="closeModal"], .commonModal__close')
            if close_btn.is_displayed():
                try:
                    close_btn.click()
                except Exception:
                    driver.execute_script("arguments[0].click();", close_btn)
                print("✅ Modal closed.", flush=True)
                break
        except Exception:
            pass
        time.sleep(0.25)

    dismiss_overlays(driver)
    human_settle(None, 200, 350)

    print("Selecting departure city...", flush=True)
    from_label = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, 'label[for="fromCity"]')))
    ActionChains(driver).move_to_element(from_label).click().perform()

    from_input = wait.until(EC.visibility_of_element_located((By.CSS_SELECTOR, "input.react-autosuggest__input")))
    human_settle(None, 180, 320)
    from_input.send_keys(origin)

    if not wait_for_selector_js(driver, 'li[role="option"]', timeout_s=7.0, poll_s=0.2):
        raise Exception(f"No suggestions loaded for origin {origin}")
    human_settle(None, 200, 350)
    driver.execute_script("let opt = document.querySelector('li[role=\"option\"]'); if (opt) opt.click();")
    human_settle(None, 250, 450)

    print("Selecting destination city...", flush=True)
    try:
        to_input = driver.find_element(By.CSS_SELECTOR, "input.react-autosuggest__input")
        if not to_input.is_displayed():
            raise Exception("Hidden")
    except Exception:
        to_label = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, 'label[for="toCity"]')))
        ActionChains(driver).move_to_element(to_label).click().perform()
        to_input = wait.until(EC.visibility_of_element_located((By.CSS_SELECTOR, "input.react-autosuggest__input")))

    human_settle(None, 180, 320)
    to_input.send_keys(dest)

    if not wait_for_selector_js(driver, 'li[role="option"]', timeout_s=7.0, poll_s=0.2):
        raise Exception(f"No suggestions loaded for destination {dest}")
    human_settle(None, 200, 350)
    driver.execute_script("let opt = document.querySelector('li[role=\"option\"]'); if (opt) opt.click();")
    human_settle(None, 250, 450)

    target_month_short = target_date.strftime("%b")[:3]
    target_month_full = target_date.strftime("%B")
    target_day_zero = f"{target_date.day:02d}"
    target_year = str(target_date.year)

    print(f"Selecting date: {target_month_short} {target_day_zero}, {target_year}...", flush=True)

    js_click_date = f"""
        let cells = document.querySelectorAll('.DayPicker-Day');
        for (let c of cells) {{
            let aria = c.getAttribute('aria-label');
            if (aria) {{
                let parts = aria.split(' ');
                if (parts.length >= 4) {{
                    let cMonth = parts[1].substring(0, 3);
                    let cDay = parts[2];
                    let cYear = parts[3];

                    if (cMonth === '{target_month_short}' && cYear === '{target_year}') {{
                        if (cDay === '{target_day_zero}' || cDay === parseInt('{target_day_zero}', 10).toString()) {{
                            if (c.getAttribute('aria-disabled') === 'true') return false;
                            let inner = c.querySelector('.dateInnerCell') || c;
                            inner.click();
                            return true;
                        }}
                    }}
                }}
            }}
        }}
        return false;
    """

    js_navigate_calendar = f"""
        let targetTime = new Date('{target_month_full} 1, {target_year}').getTime();
        let captions = document.querySelectorAll('.DayPicker-Caption > div');

        if (captions.length > 0) {{
            let visibleStr = captions[0].innerText.replace(/[^a-zA-Z0-9 ]/g, '').trim();
            let visibleTime = new Date(visibleStr.replace(' ', ' 1, ')).getTime();

            if (!isNaN(visibleTime) && targetTime < visibleTime) {{
                let prevBtn = document.querySelector('span[aria-label="Previous Month"], .DayPicker-NavButton--prev');
                if (prevBtn && prevBtn.getAttribute('aria-disabled') !== 'true') {{
                    prevBtn.click();
                    return;
                }}
            }}
        }}

        let nextBtn = document.querySelector('span[aria-label="Next Month"], .DayPicker-NavButton--next');
        if (nextBtn) nextBtn.click();
    """

    date_selected = bool(driver.execute_script(js_click_date))
    if not date_selected:
        try:
            departure_label = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, 'label[for="departure"]')))
            ActionChains(driver).move_to_element(departure_label).click().perform()
            wait_for_selector_js(driver, ".DayPicker-Day", timeout_s=5.0, poll_s=0.2)
        except Exception:
            pass

        for _ in range(12):
            if driver.execute_script(js_click_date):
                date_selected = True
                break
            prev_cap = driver.execute_script(
                "let c = document.querySelector('.DayPicker-Caption > div'); return c ? c.innerText : '';"
            )
            driver.execute_script(js_navigate_calendar)
            wait_until_condition(
                None,
                lambda pc=prev_cap: driver.execute_script(
                    "let c = document.querySelector('.DayPicker-Caption > div'); return c ? c.innerText : '';"
                ) != pc,
                timeout_ms=2000,
                poll_ms=150,
            )
            human_settle(None, 120, 220)

    if not date_selected:
        raise Exception(f"Failed to select departure date {target_month_short} {target_day_zero}, {target_year}")

    human_settle(None, 250, 450)
    print("Submitting search...", flush=True)
    search_btn = wait.until(
        EC.element_to_be_clickable(
            (By.CSS_SELECTOR, 'button.widgetSearchBtn, a.widgetSearchBtn, p[data-cy="submit"] button, p[data-cy="submit"] a')
        )
    )
    ActionChains(driver).move_to_element(search_btn).click().perform()


def apply_stop_filter(driver, target_stop: str) -> bool:
    """
    Clears active stop filters and activates target_stop ('Non Stop' or '1 Stop'),
    polling dynamically for DOM updates instead of burning fixed 6.5s sleeps.
    """
    before_sig = driver.execute_script(
        f"let c = document.querySelectorAll(\"{CARD_SELECTOR}\"); return c.length + ':' + (c[0] ? c[0].innerText.slice(0, 40) : '');"
    )
    cleared = bool(
        driver.execute_script("""
            let clearBtns = Array.from(document.querySelectorAll('*')).filter(
                el => el.innerText === 'Clear All' && el.tagName !== 'SCRIPT' && el.children.length === 0
            );
            if (clearBtns.length > 0) {
                clearBtns[0].click();
                return true;
            }
            let clicked = false;
            let activePills = document.querySelectorAll('.filterPillActive');
            activePills.forEach(pill => {
                if (pill.innerText && (pill.innerText.includes('Non Stop') || pill.innerText.includes('1 Stop'))) {
                    pill.click();
                    clicked = true;
                }
            });
            return clicked;
        """)
    )
    if cleared:
        wait_until_condition(
            None,
            lambda bs=before_sig: driver.execute_script(
                f"let c = document.querySelectorAll(\"{CARD_SELECTOR}\"); return (c.length + ':' + (c[0] ? c[0].innerText.slice(0, 40) : '')) !== arguments[0];",
                bs,
            ),
            timeout_ms=2500,
            poll_ms=200,
        )
        human_settle(None, 200, 380)

    mid_sig = driver.execute_script(
        f"let c = document.querySelectorAll(\"{CARD_SELECTOR}\"); return c.length + ':' + (c[0] ? c[0].innerText.slice(0, 40) : '');"
    )
    applied = bool(
        driver.execute_script(
            """
            let target = arguments[0];
            let pills = document.querySelectorAll('.filterPill');
            for (let pill of pills) {
                if (pill.innerText && pill.innerText.includes(target)) {
                    if (!pill.classList.contains('filterPillActive')) {
                        pill.click();
                    }
                    return true;
                }
            }
            return false;
            """,
            target_stop,
        )
    )
    if applied:
        wait_until_condition(
            None,
            lambda ms=mid_sig: driver.execute_script(
                f"let c = document.querySelectorAll(\"{CARD_SELECTOR}\"); return (c.length + ':' + (c[0] ? c[0].innerText.slice(0, 40) : '')) !== arguments[0];",
                ms,
            ),
            timeout_ms=3500,
            poll_ms=200,
        )
        human_settle(None, 300, 500)
    return applied


def parse_mmt_cards(raw_cards: list[dict], origin: str, dest: str, is_one_stop_phase: bool = False) -> list[dict]:
    """
    Validates & normalizes MMT card texts in Python:
    - Bidirectional alternate-airport blocking (NMI/HDO/GOX/Mopa/Hindon/Navi Mumbai)
    - Fixed safe INR price parsing (eliminates [₹|Rs] bug)
    - Multi-leg flight number preservation ('6E-101/6E-202') for connecting flights
    - Canonical airline name recovery via carrier prefix
    """
    origin_u, dest_u = origin.upper(), dest.upper()
    unique: dict[tuple[str, str], dict] = {}

    for item in raw_cards or []:
        card_text = item.get("text") or ""
        if len(card_text) < 25:
            continue
        if has_alternate_airport(card_text, origin_u, dest_u):
            continue

        upper_text = card_text.upper()
        lower_text = card_text.lower()
        orig_cities = CITY_MAP.get(origin_u, ())
        dest_cities = CITY_MAP.get(dest_u, ())
        has_origin = bool(re.search(rf"\b{re.escape(origin_u)}\b", upper_text)) or any(c in lower_text for c in orig_cities)
        has_dest = bool(re.search(rf"\b{re.escape(dest_u)}\b", upper_text)) or any(c in lower_text for c in dest_cities)
        if not (has_origin and has_dest):
            continue

        prices = parse_inr_prices(card_text, min_fare=1500.0, max_fare=75000.0)
        if not prices:
            continue
        clean_price = min(prices)

        fn_matches = CARRIER_FLIGHT_RE.findall(card_text)
        if not fn_matches:
            continue

        norm_nums = []
        for prefix, num in fn_matches:
            fn = f"{prefix.upper()}-{num}"
            if fn not in norm_nums:
                norm_nums.append(fn)

        if is_one_stop_phase and len(norm_nums) == 1:
            flight_number = f"{norm_nums[0]}/1STOP"
        else:
            flight_number = "/".join(norm_nums)

        lines = [l.strip() for l in card_text.split("\n") if l.strip()]
        airline = ""
        for i, line in enumerate(lines[:10]):
            if CARRIER_FLIGHT_RE.search(line):
                if i > 0:
                    airline = lines[i - 1]
                break
        if not airline or any(bad in airline.lower() for bad in ("unknown", "partner", "view fares", "makemytrip")):
            airline = infer_airline_from_flight_no(norm_nums[0], fallback="MakeMyTrip")

        dep_time = (item.get("dep_time") or "").strip()
        if not re.match(r"^\d{2}:\d{2}$", dep_time):
            times = re.findall(r"\b(\d{2}:\d{2})\b", card_text)
            dep_time = times[0] if times else ""
        if not dep_time:
            continue

        key = (flight_number, dep_time)
        if key not in unique or clean_price < unique[key]["total_fare"]:
            unique[key] = {
                "airline": airline,
                "flight_number": flight_number,
                "departure_time": dep_time,
                "total_fare": clean_price,
            }

    return list(unique.values())


def extract_flights_from_dom(driver, origin: str, dest: str, is_one_stop_phase: bool = False) -> list[dict]:
    js_collect = f"""
        let cards = document.querySelectorAll("{CARD_SELECTOR}");
        return Array.from(cards).map(card => {{
            let depNode = card.querySelector('.flightCard_time');
            let depTime = "";
            if (depNode && /\\d{{2}}:\\d{{2}}/.test(depNode.innerText || "")) {{
                depTime = depNode.innerText.match(/\\b(\\d{{2}}:\\d{{2}})\\b/)[0];
            }}
            return {{ text: card.innerText || "", dep_time: depTime }};
        }});
    """

    collected: dict[str, dict] = {}
    stagnant = 0

    for _ in range(28):
        batch = driver.execute_script(js_collect) or []
        prev_count = len(collected)
        for item in batch:
            txt = (item.get("text") or "").strip()
            if len(txt) >= 25 and txt not in collected:
                collected[txt] = item

        prev_y = driver.execute_script("return window.scrollY;")
        driver.execute_script("window.scrollBy(0, 1000);")
        wait_until_condition(
            None,
            lambda py=prev_y: driver.execute_script("return window.scrollY;") != py,
            timeout_ms=800,
            poll_ms=160,
        )
        human_settle(None, 220, 380)

        at_bottom = bool(
            driver.execute_script(
                "return Math.ceil(window.innerHeight + window.scrollY) >= document.body.scrollHeight - 4;"
            )
        )
        if at_bottom:
            human_settle(None, 350, 550)
            for item in driver.execute_script(js_collect) or []:
                txt = (item.get("text") or "").strip()
                if len(txt) >= 25 and txt not in collected:
                    collected[txt] = item
            break

        if len(collected) == prev_count:
            stagnant += 1
            if stagnant >= 4:
                break
        else:
            stagnant = 0

    return parse_mmt_cards(list(collected.values()), origin, dest, is_one_stop_phase=is_one_stop_phase)


def get_mmt_cooldown_seconds() -> int:
    """Returns escalating full-refill backoff duration (35m -> 45m -> 60m) based on orchestrator retry step."""
    explicit = os.environ.get("MMT_COOLDOWN_SECONDS", "").strip()
    if explicit.isdigit():
        return int(explicit)
    step = int(os.environ.get("SCRAPER_COOLDOWN_STEP", "0") or "0")
    idx = min(max(step, 0), len(MMT_BACKOFF_SCHEDULE_SECONDS) - 1)
    return MMT_BACKOFF_SCHEDULE_SECONDS[idx]


def run_mmt_multi_scraper() -> int:
    install_winerror6_hooks()
    setup_scraper_logging()

    if not has_any_pending_slots(SOURCE_NAME, TOP_20_ROUTES, ADVANCE_WINDOWS):
        print(f"⏩ {SOURCE_NAME}: All 100/100 slots already collected today. Skipping browser launch.", flush=True)
        write_pipeline_status("DONE", reason="All slots already collected today", slots_scraped=0)
        return EXIT_OK

    print(
        "Launching MakeMyTrip Pipeline Scraper (Dynamic Waits + Auto-Chrome-Version + Cooperative Yield)...",
        flush=True,
    )
    user_data_dir = os.path.join(os.getcwd(), "mmt_browser_profile")
    profile_name = os.path.basename(user_data_dir)
    managed = is_orchestrator_managed()

    slots_scraped_this_run = 0
    consecutive_waf_blocks = 0
    exit_code = EXIT_OK
    abort_run = False

    for route_idx, route in enumerate(TOP_20_ROUTES):
        if abort_run:
            break
        origin, dest = route.split("-")
        is_last_route = (route_idx == len(TOP_20_ROUTES) - 1)

        if all(is_already_scraped(route, w, SOURCE_NAME) for w in ADVANCE_WINDOWS):
            print(f"\n⏩ Route {route} completely skipped (already collected today). Moving immediately to next.", flush=True)
            continue

        if should_yield():
            print("🤝 [MMT] Cooperative yield requested by orchestrator before route start.", flush=True)
            write_pipeline_status(
                "YIELDED",
                reason="Cooperative yield requested by orchestrator",
                slots_scraped=slots_scraped_this_run,
            )
            exit_code = EXIT_YIELDED
            break

        print("\n==================================================", flush=True)
        print(f"🛫 STARTING ROUTE [{route_idx + 1}/20]: {route}", flush=True)
        print("==================================================", flush=True)

        driver = None
        try:
            driver, wait = launch_mmt_driver(user_data_dir)

            session_warmed_up = False
            scraped_any_window = False

            for win_idx, window in enumerate(ADVANCE_WINDOWS):
                if abort_run:
                    break
                is_last_window = (win_idx == len(ADVANCE_WINDOWS) - 1)

                if should_yield():
                    print("🤝 [MMT] Cooperative yield requested by orchestrator. Closing cleanly...", flush=True)
                    write_pipeline_status(
                        "YIELDED",
                        reason="Cooperative yield requested by orchestrator",
                        slots_scraped=slots_scraped_this_run,
                    )
                    exit_code = EXIT_YIELDED
                    abort_run = True
                    break

                if is_already_scraped(route, window, SOURCE_NAME):
                    print(f"⏩ MMT: {route} | T+{window} already collected today. Skipping.", flush=True)
                    continue

                if managed and MANAGED_BURST_SLOTS > 0 and slots_scraped_this_run >= MANAGED_BURST_SLOTS:
                    cd_sec = get_mmt_cooldown_seconds()
                    reason = f"Proactive {slots_scraped_this_run}-slot MMT burst complete; resting for bucket refill"
                    print(f"⏳ [MMT] {reason} ({cd_sec // 60}m cooldown)...", flush=True)
                    force_close_mmt_driver(driver)
                    driver = None
                    kill_stale_mmt_chrome(profile_name)
                    reset_profile_directory(user_data_dir, label="MMT")
                    write_pipeline_status(
                        "COOLDOWN",
                        cooldown_seconds=cd_sec,
                        reason=reason,
                        slots_scraped=slots_scraped_this_run,
                    )
                    exit_code = EXIT_COOLDOWN
                    abort_run = True
                    break

                scraped_any_window = True
                target_date = datetime.now(IST) + timedelta(days=window)
                url_date = target_date.strftime("%d/%m/%Y")

                print(f"\n--- MMT Scraping: {route} | T+{window} Days ({url_date}) ---", flush=True)

                success = False
                hard_http2_blocked = False
                for attempt in range(1, 3):
                    try:
                        if not session_warmed_up:
                            perform_ui_warmup(driver, wait, origin, dest, target_date)
                            session_warmed_up = True
                        else:
                            direct_url = (
                                f"https://www.makemytrip.com/flight/search?"
                                f"itinerary={origin}-{dest}-{url_date}&tripType=O&paxType=A-1_C-0_I-0"
                                f"&intl=false&cabinClass=E&lang=eng"
                            )
                            safe_driver_get(driver, direct_url)

                        render_state = {"val": "TIMEOUT", "reason": None, "is_http2": False}

                        def _check_mmt_ready():
                            b_reason, b_http2 = get_block_reason(driver)
                            if b_reason:
                                render_state["val"] = "BLOCKED"
                                render_state["reason"] = b_reason
                                render_state["is_http2"] = b_http2
                                return True
                            if driver.execute_script(f'return document.querySelectorAll("{CARD_SELECTOR}").length > 0;'):
                                render_state["val"] = "CARDS"
                                return True
                            if is_no_flights_page(driver):
                                render_state["val"] = "EMPTY"
                                return True
                            return False

                        wait_until_condition(None, _check_mmt_ready, timeout_ms=20000, poll_ms=350)

                        if render_state["val"] == "BLOCKED":
                            raise WafBlockException(
                                render_state["reason"] or "WAF Block triggered on search URL",
                                is_http2=render_state["is_http2"],
                            )

                        if render_state["val"] == "EMPTY":
                            print(f"ℹ️ MMT returned no flights for {route} T+{window}. Logging NULL.", flush=True)
                            save_null_slot("MakeMyTrip", route, window, SOURCE_NAME)
                            consecutive_waf_blocks = 0
                            slots_scraped_this_run += 1
                            success = True
                            break

                        dismiss_overlays(driver)

                        flights = []
                        max_reloads = 2
                        for refresh_count in range(1, max_reloads + 1):
                            print(f"Waiting for flight cards to render (Try {refresh_count}/{max_reloads})...", flush=True)
                            try:
                                b_reason, b_http2 = get_block_reason(driver)
                                if b_reason:
                                    raise WafBlockException(b_reason, is_http2=b_http2)

                                wait_until_condition(None, _check_mmt_ready, timeout_ms=15000, poll_ms=300)
                                if render_state["val"] == "BLOCKED":
                                    raise WafBlockException(
                                        render_state["reason"] or "WAF Block during card wait",
                                        is_http2=render_state["is_http2"],
                                    )
                                if render_state["val"] == "EMPTY":
                                    break
                                if render_state["val"] != "CARDS":
                                    raise TimeoutError("Flight cards did not render within 15s.")

                                human_settle(None, 400, 700)

                                print("🔄 Phase 1: Extracting Non-Stop flights via pills...", flush=True)
                                apply_stop_filter(driver, "Non Stop")
                                non_stop_flights = extract_flights_from_dom(driver, origin, dest, is_one_stop_phase=False)
                                flights.extend(non_stop_flights)

                                driver.execute_script("window.scrollTo(0, 0);")
                                human_settle(None, 250, 450)

                                print("🔄 Phase 2: Extracting 1-Stop flights via pills...", flush=True)
                                apply_stop_filter(driver, "1 Stop")
                                one_stop_flights = extract_flights_from_dom(driver, origin, dest, is_one_stop_phase=True)
                                flights.extend(one_stop_flights)

                                if flights:
                                    break
                                if is_no_flights_page(driver):
                                    break
                                b_reason, b_http2 = get_block_reason(driver)
                                if b_reason:
                                    raise WafBlockException(b_reason, is_http2=b_http2)

                                if refresh_count < max_reloads:
                                    print("⚠️ Zero flights parsed on this render. Triggering rapid reload...", flush=True)
                                    driver.refresh()
                                    render_state["val"] = "TIMEOUT"
                                    wait_until_condition(None, _check_mmt_ready, timeout_ms=12000, poll_ms=350)
                                    if render_state["val"] == "BLOCKED":
                                        raise WafBlockException(
                                            render_state["reason"] or "WAF Block after reload",
                                            is_http2=render_state["is_http2"],
                                        )
                                    dismiss_overlays(driver)
                            except WafBlockException:
                                raise
                            except Exception as inner_e:
                                if is_dead_session_error(inner_e):
                                    raise
                                is_waf, is_http2 = is_http2_or_waf_exception(inner_e)
                                if is_waf:
                                    raise WafBlockException(str(inner_e).splitlines()[0], is_http2=is_http2) from inner_e
                                b_reason, b_http2 = get_block_reason(driver)
                                if b_reason:
                                    raise WafBlockException(b_reason, is_http2=b_http2) from inner_e
                                if refresh_count < max_reloads:
                                    print("⚠️ Page timeout or extraction failure. Triggering rapid reload...", flush=True)
                                    driver.refresh()
                                    render_state["val"] = "TIMEOUT"
                                    wait_until_condition(None, _check_mmt_ready, timeout_ms=12000, poll_ms=350)
                                    dismiss_overlays(driver)

                        if not flights:
                            if is_no_flights_page(driver):
                                print(f"ℹ️ MMT returned no flights for {route} T+{window}. Logging NULL.", flush=True)
                                save_null_slot("MakeMyTrip", route, window, SOURCE_NAME)
                                consecutive_waf_blocks = 0
                                slots_scraped_this_run += 1
                                success = True
                                break
                            b_reason, b_http2 = get_block_reason(driver)
                            if b_reason:
                                raise WafBlockException(b_reason, is_http2=b_http2)
                            raise Exception(f"Zero valid flights extracted after {max_reloads} rapid reloads.")

                        dedup: dict[tuple[str, str], dict] = {}
                        for f in flights:
                            key = (f["flight_number"], f["departure_time"])
                            if key not in dedup or f["total_fare"] < dedup[key]["total_fare"]:
                                dedup[key] = f

                        db_records = [
                            (
                                f["airline"],
                                route,
                                window,
                                round(f["total_fare"] * 0.85, 2),
                                round(f["total_fare"] * 0.15, 2),
                                f["total_fare"],
                                SOURCE_NAME,
                                f["departure_time"],
                                f["flight_number"],
                            )
                            for f in dedup.values()
                        ]
                        save_fare_rows(db_records)
                        print(f"✅ Saved {len(db_records)} verified flights (Attempt {attempt}).", flush=True)
                        consecutive_waf_blocks = 0
                        slots_scraped_this_run += 1
                        success = True
                        break

                    except Exception as e:
                        err_text = str(e).strip()
                        short_err = err_text.splitlines()[0] if err_text else type(e).__name__
                        print(f"⚠️ Attempt {attempt} failed: {short_err}", flush=True)
                        session_warmed_up = False

                        if is_dead_session_error(e):
                            print("🔄 Dead Chrome session detected! Force-closing and relaunching fresh MMT browser...", flush=True)
                            force_close_mmt_driver(driver)
                            driver = None
                            kill_stale_mmt_chrome(profile_name)
                            if not (attempt == 2 and is_last_window):
                                time.sleep(2.5)
                                driver, wait = launch_mmt_driver(user_data_dir)
                            continue

                        is_waf, is_http2 = is_http2_or_waf_exception(e)
                        if not is_waf and driver is not None:
                            b_reason, b_http2 = get_block_reason(driver)
                            if b_reason:
                                print(f"🛡️ Detected underlying block page: {b_reason}", flush=True)
                                is_waf, is_http2 = True, b_http2

                        if is_waf:
                            if is_http2:
                                print(
                                    "🛡️ Hard HTTP/2 / Akamai network block detected! Resetting profile + browser...",
                                    flush=True,
                                )
                                force_close_mmt_driver(driver)
                                driver = None
                                kill_stale_mmt_chrome(profile_name)
                                reset_profile_directory(user_data_dir, label="MMT")
                                if attempt == 1:
                                    time.sleep(5)
                                    driver, wait = launch_mmt_driver(user_data_dir)
                                    continue
                                hard_http2_blocked = True
                                consecutive_waf_blocks += 1
                                break
                            else:
                                print("🛡️ WAF Firewall Block detected! Engaging CDP purge + retry...", flush=True)
                                clear_browser_data(driver)
                                if attempt == 1:
                                    time.sleep(4)
                                    continue
                                consecutive_waf_blocks += 1
                                break

                        if attempt == 1:
                            time.sleep(4)

                bucket_wall_hit = (
                    consecutive_waf_blocks >= 1 and slots_scraped_this_run >= MMT_BUCKET_SOFT_THRESHOLD
                )
                if not success and managed and (
                    hard_http2_blocked
                    or bucket_wall_hit
                    or consecutive_waf_blocks >= CONSECUTIVE_BLOCK_THRESHOLD
                ):
                    cd_sec = get_mmt_cooldown_seconds()
                    if hard_http2_blocked:
                        reason = f"Akamai HTTP/2 block (ERR_HTTP2_PROTOCOL_ERROR) persisted after profile reset ({slots_scraped_this_run} slots scraped)"
                    elif bucket_wall_hit:
                        reason = f"MMT ~20-25 slot bucket exhausted after {slots_scraped_this_run} slots"
                    else:
                        reason = f"MMT WAF persisted ({consecutive_waf_blocks} consecutive blocked slots)"
                    print(
                        f"🛑 [MMT] {reason}. Resetting profile and yielding slot for {cd_sec // 60}m backoff...",
                        flush=True,
                    )
                    force_close_mmt_driver(driver)
                    driver = None
                    kill_stale_mmt_chrome(profile_name)
                    reset_profile_directory(user_data_dir, label="MMT")
                    write_pipeline_status(
                        "COOLDOWN",
                        cooldown_seconds=cd_sec,
                        reason=reason,
                        slots_scraped=slots_scraped_this_run,
                    )
                    exit_code = EXIT_COOLDOWN
                    abort_run = True
                    break

                if success and not abort_run and not is_last_window:
                    jitter = random.uniform(3.5, 6.5)
                    print(f"⏳ Cooling down for {round(jitter, 1)}s...", flush=True)
                    time.sleep(jitter)

            if scraped_any_window and not abort_run and not is_last_route:
                route_jitter = random.uniform(8.0, 14.0)
                print(f"\n⏳ Route complete. Cooling down for {round(route_jitter, 1)}s before next route...", flush=True)
                time.sleep(route_jitter)

        except Exception as e:
            short_err = str(e).splitlines()[0] if str(e) else repr(e)
            print(f"❌ Route Scrape failed. Exception: {short_err}", flush=True)
            traceback.print_exc()
        finally:
            if driver:
                force_close_mmt_driver(driver)
                driver = None
            kill_stale_mmt_chrome(profile_name)
            time.sleep(1.2)

            if not abort_run and not is_last_route:
                safety_sleep = random.uniform(10.0, 18.0)
                print(
                    f"🛡️ Anti-Bot Safety Rest: Pausing for {round(safety_sleep, 1)}s before launching next route session...",
                    flush=True,
                )
                time.sleep(safety_sleep)

    if exit_code == EXIT_OK:
        write_pipeline_status("DONE", reason="Pass complete", slots_scraped=slots_scraped_this_run)
        print("\n🎉 MakeMyTrip Batch Scraping Complete!", flush=True)
    return exit_code


if __name__ == "__main__":
    sys.exit(run_mmt_multi_scraper())