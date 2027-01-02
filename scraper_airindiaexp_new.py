import os
import random
import re
import sys
import time
from datetime import datetime, timedelta

from patchright.sync_api import sync_playwright

from scraper_utils import (
    ADVANCE_WINDOWS,
    EXIT_COOLDOWN,
    EXIT_OK,
    EXIT_YIELDED,
    IST,
    TOP_20_ROUTES,
    has_alternate_airport,
    has_any_pending_slots,
    human_settle,
    install_winerror6_hooks,
    is_already_scraped,
    is_orchestrator_managed,
    parse_inr_prices,
    save_fare_rows,
    save_null_slot,
    setup_scraper_logging,
    should_yield,
    wait_until_condition,
    write_pipeline_status,
)

SOURCE_NAME = "Air India Express Direct"
WAF_RESET_THRESHOLD = 2          # 2 continuous WAF blocks/stalls -> full WAF browser reset
SKELETON_TIMEOUT_THRESHOLD = 2   # 2 continuous 35s skeleton hangs -> treat as silent WAF block
COOLDOWN_SECONDS = 30 * 60       # 30 minutes straight if error persists after WAF reset
MAX_COOLDOWNS_PER_RUN = 8


class WafBlockException(Exception):
    """Raised when Air India Express triggers 'Take a Break' or silent WAF skeleton stalling."""
    pass


def clear_browser_data(page) -> None:
    try:
        client = page.context.new_cdp_session(page)
        client.send("Network.clearBrowserCookies")
        client.send("Network.clearBrowserCache")
        page.evaluate("window.localStorage.clear(); window.sessionStorage.clear();")
        print("🧹 CDP: Cleared poisoned browser session storage and Akamai cookies.", flush=True)
    except Exception:
        pass


def ensure_live_browser(p, browser, is_headless: bool):
    """Returns a healthy Patchright browser, relaunching cleanly if Chromium disconnected."""
    try:
        if browser is not None and browser.is_connected():
            return browser
    except Exception:
        pass
    try:
        if browser is not None:
            browser.close()
    except Exception:
        pass
    print("🔄 [Air India Express] Browser disconnected/closed. Relaunching fresh browser...", flush=True)
    return p.chromium.launch(headless=is_headless)


def click_red_zone_while_loading(page, max_timeout: float = 35.0) -> str:
    """
    Simulates authentic human clicking inside the red scribble zone on the left margin.
    Outputs terminal logs on EVERY click showing coordinates, hold time, delay, and page state.
    """
    start_time = time.time()
    click_count = 0

    viewport = page.viewport_size or {"width": 1920, "height": 1080}
    w, h = viewport["width"], viewport["height"]

    x_min, x_max = int(w * 0.03), int(w * 0.16)
    y_min, y_max = int(h * 0.20), int(h * 0.80)

    print(
        f"🖱️ [Red-Zone Clicker] Started! Zone bounds: X[{x_min}..{x_max}], Y[{y_min}..{y_max}] (Viewport: {w}x{h})",
        flush=True,
    )

    curr_x = random.randint(x_min, x_max)
    curr_y = random.randint(y_min, y_max)
    try:
        page.mouse.move(curr_x, curr_y)
    except Exception:
        pass

    while time.time() - start_time < max_timeout:
        try:
            txt = page.evaluate("() => document.body ? document.body.innerText : ''")
        except Exception:
            txt = ""

        lower_txt = txt.lower()

        if "flight details" in lower_txt or "departing flights" in lower_txt:
            elapsed = time.time() - start_time
            print(f"🎉 Flights rendered! (Delivered {click_count} clicks in red zone in {elapsed:.2f}s)", flush=True)
            return "SUCCESS"

        if "we couldn't find any flights" in lower_txt or "no flights scheduled" in lower_txt:
            elapsed = time.time() - start_time
            print(f"ℹ️ 'No flights' detected after {click_count} clicks in {elapsed:.2f}s.", flush=True)
            return "NO_FLIGHTS"

        if "take a break" in lower_txt or "search after some time" in lower_txt:
            elapsed = time.time() - start_time
            print(f"🛡️ WAF 'Take a Break' detected on page after {click_count} clicks in {elapsed:.2f}s!", flush=True)
            return "WAF_BLOCKED"

        drift_x = random.randint(-25, 25)
        drift_y = random.randint(-45, 45)
        target_x = max(x_min, min(x_max, curr_x + drift_x))
        target_y = max(y_min, min(y_max, curr_y + drift_y))

        steps = random.randint(3, 5)
        for s in range(1, steps + 1):
            ix = curr_x + (target_x - curr_x) * (s / steps)
            iy = curr_y + (target_y - curr_y) * (s / steps)
            try:
                page.mouse.move(ix, iy)
            except Exception:
                pass
            time.sleep(random.uniform(0.008, 0.014))

        curr_x, curr_y = int(target_x), int(target_y)

        hold_duration = random.uniform(0.05, 0.09)
        delay_duration = random.uniform(0.16, 0.28)

        try:
            page.mouse.down()
            time.sleep(hold_duration)
            page.mouse.up()
            click_count += 1
        except Exception:
            pass

        elapsed_now = time.time() - start_time
        hold_ms = int(hold_duration * 1000)
        delay_ms = int(delay_duration * 1000)
        print(
            f"  🖱️ [Click #{click_count:02d} | +{elapsed_now:.2f}s] Coords: ({curr_x}, {curr_y}) | "
            f"Hold: {hold_ms}ms | Next Delay: {delay_ms}ms | State: SKELETAL_LOADING",
            flush=True,
        )

        time.sleep(delay_duration)

    print(f"⚠️ [Red-Zone Clicker] Timed out after {max_timeout}s.", flush=True)
    return "TIMEOUT"


def parse_aiexp_text(text: str, origin: str, dest: str) -> list[dict]:
    results = []
    seen_keys = set()

    if not text:
        return results

    if "Nearby Airports" in text:
        text = text.split("Nearby Airports")[0]

    lines = [l.strip() for l in text.split("\n") if l.strip()]

    for i, line in enumerate(lines):
        if "Flight Details" not in line or i == 0:
            continue

        flight_num_line = lines[i - 1]
        if not re.search(r"\b(?:IX|I5|AI)[-\s]?\d{2,5}\b", flight_num_line, flags=re.IGNORECASE):
            continue

        # Isolate local card lines around 'Flight Details' for alternate-airport & multi-leg checks
        card_lines = lines[max(0, i - 10):min(len(lines), i + 6)]
        card_blob = "\n".join(card_lines)
        if has_alternate_airport(card_blob, origin, dest):
            continue

        # Capture all carrier flight numbers in the flight-number header line(s) (flags connecting legs with '/')
        raw_fn_matches = re.findall(r"\b(IX|I5|AI)[-\s]?(\d{2,5})\b", flight_num_line, flags=re.IGNORECASE)
        if not raw_fn_matches:
            continue

        norm_nums = []
        for prefix, num in raw_fn_matches:
            fn = f"{prefix.upper()}-{num}"
            if fn not in norm_nums:
                norm_nums.append(fn)
        flight_number = "/".join(norm_nums)

        times = [lines[j] for j in range(max(0, i - 8), i) if re.match(r"^\d{2}:\d{2}$", lines[j])]
        if not times:
            continue
        dep_time = times[0]

        total_fare = None
        for j in range(i + 1, min(i + 6, len(lines))):
            cand_line = lines[j]
            parsed = parse_inr_prices(cand_line, min_fare=1500.0, max_fare=75000.0)
            if parsed:
                total_fare = min(parsed)
                break
            if re.match(r"^[\d,]+(?:\.\d{1,2})?$", cand_line):
                try:
                    val = float(cand_line.replace(",", ""))
                    if 1500 < val < 75000:
                        total_fare = val
                        break
                except ValueError:
                    pass

        if total_fare is None:
            continue

        dedup_key = (flight_number, dep_time)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        results.append({
            "airline": "Air India Express",
            "flight_number": flight_number,
            "route": f"{origin}-{dest}",
            "base_fare": round(total_fare * 0.85, 2),
            "taxes_fees": round(total_fare * 0.15, 2),
            "total_fare": total_fare,
            "ota_source": SOURCE_NAME,
            "departure_time": dep_time,
        })

    return results


def extract_flights(page, origin: str, dest: str) -> list[dict]:
    # Dynamically wait up to 2.5s until fare figures finish hydrating (resolves immediately if already visible)
    wait_until_condition(
        page,
        lambda: any(
            tok in (page.evaluate("() => document.body ? document.body.innerText : ''") or "")
            for tok in ("₹", "INR")
        ),
        timeout_ms=2500,
        poll_ms=200,
    )
    human_settle(page, 200, 350)
    text = page.evaluate("() => document.body ? document.body.innerText : ''")
    return parse_aiexp_text(text, origin, dest)


def sleep_30_min_circuit_breaker(reason: str) -> None:
    resume_ist = (datetime.now(IST) + timedelta(seconds=COOLDOWN_SECONDS)).strftime("%H:%M:%S IST")
    print("\n" + "=" * 65, flush=True)
    print(f"🛑 [AIR INDIA EXPRESS CIRCUIT BREAKER] {reason}", flush=True)
    print(f"💤 Browser closed. Resting 30 minutes straight until {resume_ist}...", flush=True)
    print("=" * 65 + "\n", flush=True)
    time.sleep(COOLDOWN_SECONDS)
    print("⏰ [AIR INDIA EXPRESS CIRCUIT BREAKER] 30-minute rest complete! Relaunching fresh browser...", flush=True)


def run_airindia_express_scraper() -> int:
    install_winerror6_hooks()
    setup_scraper_logging()

    if not has_any_pending_slots(SOURCE_NAME, TOP_20_ROUTES, ADVANCE_WINDOWS):
        print(f"⏩ {SOURCE_NAME}: All 100/100 slots already collected today. Skipping browser launch.", flush=True)
        write_pipeline_status("DONE", reason="All slots already collected today", slots_scraped=0)
        return EXIT_OK

    print(
        "Launching Native Air India Express (Dynamic Waits + Direct URL + Cooperative Circuit Breaker)...",
        flush=True,
    )

    consecutive_waf_blocks = 0
    consecutive_skeleton_timeouts = 0
    waf_defense_attempted = False
    cooldowns_used = 0
    slots_scraped_this_run = 0
    abort_run = False
    exit_code = EXIT_OK

    with sync_playwright() as p:
        is_headless = os.environ.get("HEADLESS_MODE") == "1"
        browser = p.chromium.launch(headless=is_headless)

        try:
            for route_idx, route in enumerate(TOP_20_ROUTES):
                if abort_run:
                    break
                origin, dest = route.split("-")
                is_last_route = (route_idx == len(TOP_20_ROUTES) - 1)

                for win_idx, window in enumerate(ADVANCE_WINDOWS):
                    if abort_run:
                        break
                    is_last_slot = is_last_route and (win_idx == len(ADVANCE_WINDOWS) - 1)

                    # Cooperative yield check strictly between slots (after previous DB commit)
                    if should_yield():
                        print("🤝 [Air India Express] Cooperative yield requested by orchestrator. Closing cleanly...", flush=True)
                        write_pipeline_status(
                            "YIELDED",
                            reason="Cooperative yield requested by orchestrator",
                            slots_scraped=slots_scraped_this_run,
                        )
                        exit_code = EXIT_YIELDED
                        abort_run = True
                        break

                    if is_already_scraped(route, window, SOURCE_NAME):
                        print(f"Skipping Air India Express: {route} | T+{window} already collected today.", flush=True)
                        continue

                    future_date_obj = datetime.now(IST) + timedelta(days=window)
                    target_iso = future_date_obj.strftime("%Y-%m-%d")

                    print(f"\n--- Air India Express Scraping: {route} | T+{window} Days ({target_iso}) ---", flush=True)

                    slot_done = False
                    while not slot_done and not abort_run:
                        for attempt in range(1, 3):
                            context = None
                            try:
                                browser = ensure_live_browser(p, browser, is_headless)
                                context = browser.new_context(viewport={"width": 1920, "height": 1080})
                                page = context.new_page()

                                # Step 1: Prime cookies dynamically on homepage (resolves as soon as cookies + body hydrate)
                                page.goto("https://www.airindiaexpress.com/", wait_until="domcontentloaded", timeout=60000)
                                wait_until_condition(
                                    page,
                                    lambda: bool(
                                        page.evaluate(
                                            "() => document.readyState !== 'loading' && document.cookie.length > 0 && (document.body ? document.body.innerText.length > 80 : false)"
                                        )
                                    ),
                                    timeout_ms=8000,
                                    poll_ms=200,
                                )
                                human_settle(page, 400, 750)

                                # Step 2: Direct URL Injection
                                search_url = (
                                    f"https://www.airindiaexpress.com/flight-availability?/"
                                    f"{origin}/{dest}/{target_iso}/N/1/0/0/0/0/0/0/O/N/INR/ST/0"
                                )
                                print("🔗 Navigating directly to search URL...", flush=True)
                                page.goto(search_url, wait_until="commit", timeout=60000)

                                # Step 3: Continuous Red-Zone Clicking while skeleton loads
                                result_state = click_red_zone_while_loading(page, max_timeout=35.0)
                                human_settle(page, 250, 450)
                                text = page.evaluate("() => document.body ? document.body.innerText : ''")
                                lower_text = text.lower()

                                # Step 4: Instant WAF detection & cooldown
                                hit_take_a_break = (
                                    result_state == "WAF_BLOCKED"
                                    or "take a break" in lower_text
                                    or "search after some time" in lower_text
                                )
                                if hit_take_a_break:
                                    print("🛡️ WAF Rate Limit detected ('Take a Break')! Purging CDP and resting 16s...", flush=True)
                                    clear_browser_data(page)
                                    time.sleep(16)

                                    print("🔄 Reloading search after cooldown with active red clicks...", flush=True)
                                    page.reload(wait_until="commit")
                                    reload_state = click_red_zone_while_loading(page, max_timeout=25.0)
                                    human_settle(page, 250, 450)
                                    text = page.evaluate("() => document.body ? document.body.innerText : ''")
                                    lower_text = text.lower()

                                    if (
                                        reload_state == "WAF_BLOCKED"
                                        or "take a break" in lower_text
                                        or "search after some time" in lower_text
                                    ):
                                        raise WafBlockException("WAF Rate Limit Block ('Take a Break') persisted after reload.")

                                    if reload_state == "TIMEOUT":
                                        late_flights = extract_flights(page, origin, dest)
                                        if not late_flights:
                                            raise WafBlockException("WAF skeleton timeout after 'Take a Break' reload.")

                                if "we couldn't find any flights" in lower_text or "no flights scheduled" in lower_text:
                                    print(f"Info: Air India Express does not operate flights on {route} for T+{window}.", flush=True)
                                    save_null_slot("Air India Express", route, window, SOURCE_NAME)
                                    consecutive_waf_blocks = 0
                                    consecutive_skeleton_timeouts = 0
                                    waf_defense_attempted = False
                                    slots_scraped_this_run += 1
                                    slot_done = True
                                    break

                                # Step 5: Extract
                                flights = extract_flights(page, origin, dest)

                                if flights:
                                    rows = [
                                        (
                                            f["airline"], f["route"], window,
                                            f["base_fare"], f["taxes_fees"], f["total_fare"],
                                            f["ota_source"], f["departure_time"], f["flight_number"],
                                        )
                                        for f in flights
                                    ]
                                    save_fare_rows(rows)
                                    print(
                                        f"✅ Success: Air India Express {route} | T+{window} captured {len(flights)} flights (Attempt {attempt}).",
                                        flush=True,
                                    )
                                    consecutive_waf_blocks = 0
                                    consecutive_skeleton_timeouts = 0
                                    waf_defense_attempted = False
                                    slots_scraped_this_run += 1
                                    slot_done = True
                                    break
                                else:
                                    if result_state == "TIMEOUT":
                                        consecutive_skeleton_timeouts += 1
                                        if (
                                            consecutive_waf_blocks > 0
                                            or waf_defense_attempted
                                            or consecutive_skeleton_timeouts >= SKELETON_TIMEOUT_THRESHOLD
                                        ):
                                            raise WafBlockException(
                                                f"Silent WAF skeleton timeout (#{consecutive_skeleton_timeouts}) with zero flights."
                                            )
                                    raise Exception("Zero valid flights parsed.")

                            except WafBlockException as e:
                                consecutive_waf_blocks += 1
                                print(
                                    f"🛡️ WAF Block #{consecutive_waf_blocks} on {route} T+{window} "
                                    f"(Attempt {attempt}, waf_defense_attempted={waf_defense_attempted}): {e}",
                                    flush=True,
                                )

                                if waf_defense_attempted:
                                    try:
                                        if context is not None:
                                            context.close()
                                            context = None
                                    except Exception:
                                        pass
                                    try:
                                        if browser is not None:
                                            browser.close()
                                    except Exception:
                                        pass
                                    browser = None

                                    # Managed mode: yield slot immediately so another scraper runs during the 30m break
                                    if is_orchestrator_managed():
                                        reason = "WAF block persisted after browser reset"
                                        print(
                                            f"🛑 [Air India Express] {reason}. Yielding browser slot for {COOLDOWN_SECONDS // 60}m cooldown...",
                                            flush=True,
                                        )
                                        write_pipeline_status(
                                            "COOLDOWN",
                                            cooldown_seconds=COOLDOWN_SECONDS,
                                            reason=reason,
                                            slots_scraped=slots_scraped_this_run,
                                        )
                                        exit_code = EXIT_COOLDOWN
                                        abort_run = True
                                        break

                                    # Standalone mode: local 30-min circuit breaker
                                    if cooldowns_used >= MAX_COOLDOWNS_PER_RUN:
                                        print("❌ Max 30-min cooldowns reached for Air India Express today. Exiting cleanly.", flush=True)
                                        abort_run = True
                                        break

                                    cooldowns_used += 1
                                    sleep_30_min_circuit_breaker(
                                        f"WAF block persisted even after full WAF browser reset (Cooldown {cooldowns_used}/{MAX_COOLDOWNS_PER_RUN})."
                                    )
                                    consecutive_waf_blocks = 0
                                    consecutive_skeleton_timeouts = 0
                                    waf_defense_attempted = False
                                    browser = p.chromium.launch(headless=is_headless)
                                    break

                                elif consecutive_waf_blocks >= WAF_RESET_THRESHOLD:
                                    print(
                                        "🛡️ 2 continuous WAF blocks! Executing full WAF defense (hard browser restart + 30s reset)...",
                                        flush=True,
                                    )
                                    try:
                                        if context is not None:
                                            context.close()
                                            context = None
                                    except Exception:
                                        pass
                                    try:
                                        if browser is not None:
                                            browser.close()
                                    except Exception:
                                        pass
                                    browser = None
                                    time.sleep(30)
                                    browser = p.chromium.launch(headless=is_headless)
                                    consecutive_skeleton_timeouts = 0
                                    waf_defense_attempted = True
                                    break

                                else:
                                    time.sleep(14)

                            except Exception as e:
                                print(f"⚠️ Warning: Air India Express {route} T+{window} Attempt {attempt} failed: {e}", flush=True)
                                browser = ensure_live_browser(p, browser, is_headless)
                                if attempt == 1:
                                    time.sleep(4)
                            finally:
                                if context is not None:
                                    try:
                                        context.close()
                                    except Exception:
                                        pass
                        else:
                            slot_done = True

                    if not abort_run and not is_last_slot:
                        print("⏳ Inter-window pause (3.5-5s)...", flush=True)
                        time.sleep(random.uniform(3.5, 5.0))
        finally:
            try:
                if browser is not None:
                    browser.close()
            except Exception:
                pass

    if exit_code == EXIT_OK:
        write_pipeline_status("DONE", reason="Pass complete", slots_scraped=slots_scraped_this_run)
        print("\n🎉 Air India Express Database Scraping Complete!", flush=True)
    return exit_code


if __name__ == "__main__":
    sys.exit(run_airindia_express_scraper())
