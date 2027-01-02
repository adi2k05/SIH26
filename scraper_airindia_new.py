import os
import re
import sys
import time
from datetime import datetime, timedelta

# Use patchright instead of playwright to bypass WAF
from patchright.sync_api import sync_playwright

from scraper_utils import (
    ADVANCE_WINDOWS,
    EXIT_COOLDOWN,
    EXIT_OK,
    EXIT_YIELDED,
    IST,
    SELECT_ALL_KEY,
    TOP_20_ROUTES,
    dismiss_optional_element,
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
    wait_for_any_selector,
    wait_until_condition,
    write_pipeline_status,
)

SOURCE_NAME = "Air India Direct"
FRONTEND_ERROR_THRESHOLD = 3          # 3 continuous frontend/render errors -> 30-min rest / yield
COOLDOWN_SECONDS = 30 * 60            # 30 minutes straight
MAX_COOLDOWNS_PER_RUN = 6             # Safety cap for standalone mode

NO_FLIGHTS_PHRASES = (
    "no flights found",
    "no flights available",
    "no flights scheduled",
    "there are no flights",
    "sorry, no flights",
    "we couldn't find any flights",
    "no flights on this date",
)

FRONTEND_ERROR_PHRASES = (
    "something went wrong",
    "unable to process your request",
    "access denied",
    "please try again later",
)


class FrontendErrorException(Exception):
    """Raised when Air India shows 'Something Went Wrong' or silently hangs without rendering flights."""
    pass


def is_frontend_error_text(body_text: str) -> bool:
    lower = (body_text or "").lower()
    return any(p in lower for p in FRONTEND_ERROR_PHRASES)


def is_no_flights_text(body_text: str) -> bool:
    """Checks for genuine no-flights messages (never matches bare 'sorry' on error banners)."""
    if is_frontend_error_text(body_text):
        return False
    lower = (body_text or "").lower()
    return any(p in lower for p in NO_FLIGHTS_PHRASES)


def parse_airindia_cards(cards: list[str], origin: str, dest: str) -> list[dict]:
    results = []
    seen_keys = set()

    for raw in cards:
        if not raw or has_alternate_airport(raw, origin, dest):
            continue

        lines = [l.strip() for l in raw.split("\n") if l.strip()]

        # Extract all flight numbers on card (preserves multi-leg connecting flights as AI-101/AI-202)
        raw_matches = re.findall(r"\b(AI|IX|UK)[-\s]?(\d{2,5})\b", raw, flags=re.IGNORECASE)
        if not raw_matches:
            continue

        norm_nums = []
        for prefix, num in raw_matches:
            fn = f"{prefix.upper()}-{num}"
            if fn not in norm_nums:
                norm_nums.append(fn)
        flight_number = "/".join(norm_nums)

        fn_idx = next(
            (i for i, l in enumerate(lines) if re.search(r"\b(?:AI|IX|UK)[-\s]?\d{2,5}\b", l, flags=re.IGNORECASE)),
            0,
        )

        dep_time = next((l for l in lines[fn_idx:] if re.match(r"^\d{2}:\d{2}$", l)), None)
        if not dep_time:
            time_matches = re.findall(r"\b\d{2}:\d{2}\b", raw)
            dep_time = time_matches[0] if time_matches else None
        if not dep_time:
            continue

        upper_raw = raw.upper()
        if not (re.search(rf"\b{re.escape(origin)}\b", upper_raw) and re.search(rf"\b{re.escape(dest)}\b", upper_raw)):
            continue

        total_fare = None
        if "INR" in lines:
            inr_idx = lines.index("INR")
            price_str = lines[inr_idx + 1] if len(lines) > inr_idx + 1 else None
            if price_str and re.match(r"^[\d,]+(?:\.\d{1,2})?$", price_str):
                cand = float(price_str.replace(",", ""))
                if 1500 < cand < 75000:
                    total_fare = cand

        if total_fare is None:
            prices = parse_inr_prices(raw, min_fare=1500.0, max_fare=75000.0)
            if prices:
                total_fare = min(prices)

        if total_fare is None:
            continue

        dedup_key = (flight_number, dep_time)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        results.append({
            "airline": "Air India",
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
    cards = page.evaluate("""() => {
        const btns = Array.from(document.querySelectorAll('*')).filter(
            e => e.textContent.trim() === 'Flight Details' && e.offsetParent !== null && e.children.length === 0
        );
        return btns.map(b => {
            let card = b.closest('mat-card');
            if (card) return card.innerText;

            card = b;
            for (let i = 0; i < 12; i++) { if (card.parentElement) card = card.parentElement; }
            return card.innerText;
        });
    }""")
    return parse_airindia_cards(cards, origin, dest)


def sleep_30_min_circuit_breaker(reason: str) -> None:
    resume_ist = (datetime.now(IST) + timedelta(seconds=COOLDOWN_SECONDS)).strftime("%H:%M:%S IST")
    print("\n" + "=" * 65, flush=True)
    print(f"🛑 [AIR INDIA CIRCUIT BREAKER] {reason}", flush=True)
    print(f"💤 Browser closed. Resting 30 minutes straight until {resume_ist}...", flush=True)
    print("=" * 65 + "\n", flush=True)
    time.sleep(COOLDOWN_SECONDS)
    print("⏰ [AIR INDIA CIRCUIT BREAKER] 30-minute rest complete! Relaunching fresh browser...", flush=True)


def ensure_live_browser(p, browser, is_headless: bool):
    """Returns a healthy browser instance, relaunching if Chromium crashed or disconnected."""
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
    print("🔄 [Air India] Browser disconnected/closed. Relaunching fresh browser...", flush=True)
    return p.chromium.launch(headless=is_headless)


def run_airindia_scraper() -> int:
    install_winerror6_hooks()
    setup_scraper_logging()

    if not has_any_pending_slots(SOURCE_NAME, TOP_20_ROUTES, ADVANCE_WINDOWS):
        print(f"⏩ {SOURCE_NAME}: All 100/100 slots already collected today. Skipping browser launch.", flush=True)
        write_pipeline_status("DONE", reason="All slots already collected today", slots_scraped=0)
        return EXIT_OK

    print("Launching Air India Scraper (Dynamic Waits + Cooperative Circuit Breaker)...", flush=True)

    consecutive_frontend_errors = 0
    cooldowns_used = 0
    slots_scraped_this_run = 0
    abort_run = False
    exit_code = EXIT_OK

    with sync_playwright() as p:
        is_headless = os.environ.get("HEADLESS_MODE") == "1"
        browser = p.chromium.launch(headless=is_headless)

        try:
            for route in TOP_20_ROUTES:
                if abort_run:
                    break
                origin, dest = route.split("-")

                for window in ADVANCE_WINDOWS:
                    if abort_run:
                        break

                    if should_yield():
                        print("🤝 [Air India] Cooperative yield requested by orchestrator. Closing cleanly...", flush=True)
                        write_pipeline_status(
                            "YIELDED",
                            reason="Cooperative yield requested by orchestrator",
                            slots_scraped=slots_scraped_this_run,
                        )
                        exit_code = EXIT_YIELDED
                        abort_run = True
                        break

                    if is_already_scraped(route, window, SOURCE_NAME):
                        print(f"Skipping Air India: {route} | T+{window} already collected today.", flush=True)
                        continue

                    future_date_obj = datetime.now(IST) + timedelta(days=window)
                    target_aria = f"{future_date_obj.month}/{future_date_obj.day}/{future_date_obj.year}"
                    target_iso = future_date_obj.strftime("%Y-%m-%d")

                    print(f"--- Air India Scraping: {route} | T+{window} Days ({target_iso}) ---", flush=True)

                    slot_done = False
                    while not slot_done and not abort_run:
                        for attempt in range(1, 3):
                            context = None
                            try:
                                browser = ensure_live_browser(p, browser, is_headless)
                                context = browser.new_context(viewport={"width": 1920, "height": 1080})
                                page = context.new_page()

                                page.goto("https://www.airindia.com/", wait_until="domcontentloaded", timeout=60000)

                                wait_for_any_selector(
                                    page,
                                    [
                                        "input.ai-autocomplete-input",
                                        "button:has-text('Accept All')",
                                        "#simplifiedLoginModal button.btn-close",
                                    ],
                                    timeout_ms=20000,
                                    poll_ms=200,
                                )
                                human_settle(page, 250, 450)

                                if dismiss_optional_element(page, page.get_by_text("Accept All", exact=True), timeout_ms=2000):
                                    human_settle(page, 250, 450)

                                if dismiss_optional_element(page, "#simplifiedLoginModal button.btn-close", timeout_ms=1200):
                                    human_settle(page, 200, 350)

                                page.locator("input.ai-autocomplete-input").first.wait_for(state="visible", timeout=12000)

                                page.get_by_text("One Way", exact=True).first.click(timeout=6000)
                                human_settle(page, 180, 320)

                                # --- ORIGIN (Dynamic dropdown wait) ---
                                origin_input = page.locator("input.ai-autocomplete-input").nth(0)
                                origin_input.click()
                                page.keyboard.press(SELECT_ALL_KEY)
                                page.keyboard.press("Backspace")
                                human_settle(page, 120, 220)
                                page.keyboard.type(origin, delay=120)
                                page.locator("mat-option").first.wait_for(state="visible", timeout=6000)
                                human_settle(page, 150, 280)
                                page.locator("mat-option").first.click(timeout=6000)
                                human_settle(page, 250, 450)

                                # --- DESTINATION (Dynamic dropdown wait) ---
                                dest_input = page.locator("input.ai-autocomplete-input").nth(1)
                                dest_input.click()
                                page.keyboard.press(SELECT_ALL_KEY)
                                page.keyboard.press("Backspace")
                                human_settle(page, 120, 220)
                                page.keyboard.type(dest, delay=120)
                                page.locator("mat-option").first.wait_for(state="visible", timeout=6000)
                                human_settle(page, 150, 280)
                                page.locator("mat-option").first.click(timeout=6000)
                                human_settle(page, 250, 450)

                                # --- DATE PICKER (Dynamic calendar render & month-flip wait) ---
                                page.get_by_text("Select Date", exact=True).first.click(timeout=6000)
                                page.locator("button.mat-calendar-body-cell").first.wait_for(state="visible", timeout=6000)
                                human_settle(page, 150, 280)

                                target_cell_sel = f'button.mat-calendar-body-cell[aria-label="{target_aria}"]'
                                for _ in range(4):
                                    if page.locator(target_cell_sel).count() > 0:
                                        break
                                    prev_cells = page.locator("button.mat-calendar-body-cell").first.get_attribute("aria-label")
                                    page.get_by_role("button", name="Next month").first.click()
                                    wait_until_condition(
                                        page,
                                        lambda prev=prev_cells: (
                                            page.locator(target_cell_sel).count() > 0
                                            or page.locator("button.mat-calendar-body-cell").first.get_attribute("aria-label") != prev
                                        ),
                                        timeout_ms=2500,
                                        poll_ms=120,
                                    )
                                    human_settle(page, 120, 220)

                                page.locator(target_cell_sel).first.click(timeout=6000)
                                human_settle(page, 250, 450)

                                page.get_by_role("button", name="Search", exact=True).first.click(timeout=20000)

                                flights_loaded = False
                                no_flights_scheduled = False

                                poll_deadline = time.monotonic() + 60.0
                                while time.monotonic() < poll_deadline:
                                    try:
                                        body_text = page.locator("body").inner_text()
                                    except Exception:
                                        body_text = ""

                                    if is_frontend_error_text(body_text):
                                        print("⚠️ Frontend error detected! Rapidly refreshing page to bypass...", flush=True)
                                        bypass_success = False
                                        for refresh_count in range(1, 5):
                                            print(f"🔄 Rapid reload attempt {refresh_count}/4...", flush=True)
                                            page.reload(wait_until="domcontentloaded", timeout=45000)

                                            reload_deadline = time.monotonic() + 20.0
                                            while time.monotonic() < reload_deadline:
                                                page.wait_for_timeout(500)
                                                try:
                                                    refresh_text = page.locator("body").inner_text()
                                                except Exception:
                                                    refresh_text = ""
                                                if "Flight Details" in refresh_text:
                                                    flights_loaded = True
                                                    bypass_success = True
                                                    break
                                                if is_frontend_error_text(refresh_text):
                                                    break
                                                if is_no_flights_text(refresh_text):
                                                    no_flights_scheduled = True
                                                    bypass_success = True
                                                    break

                                            if bypass_success:
                                                break

                                        if bypass_success:
                                            break
                                        raise FrontendErrorException("Air India frontend error persisted after rapid reloads.")

                                    if "Flight Details" in body_text:
                                        flights_loaded = True
                                        break
                                    if is_no_flights_text(body_text):
                                        no_flights_scheduled = True
                                        break
                                    page.wait_for_timeout(500)

                                if no_flights_scheduled:
                                    print(f"Info: Air India does not operate flights on {route} for T+{window}.", flush=True)
                                    save_null_slot("Air India", route, window, SOURCE_NAME)
                                    consecutive_frontend_errors = 0
                                    slots_scraped_this_run += 1
                                    slot_done = True
                                    break

                                if not flights_loaded:
                                    raise FrontendErrorException("Flight list never rendered (silent WAF hold or frontend hang).")

                                wait_until_condition(
                                    page,
                                    lambda: "INR" in (page.locator("body").inner_text() or ""),
                                    timeout_ms=3000,
                                    poll_ms=200,
                                )
                                human_settle(page, 250, 400)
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
                                        f"✅ Success: Air India {route} | T+{window} captured {len(flights)} flights (Attempt {attempt}).",
                                        flush=True,
                                    )
                                    consecutive_frontend_errors = 0
                                    slots_scraped_this_run += 1
                                    slot_done = True
                                    break
                                else:
                                    raise Exception("Zero valid flights parsed from card texts.")

                            except FrontendErrorException as e:
                                consecutive_frontend_errors += 1
                                print(
                                    f"⚠️ Frontend/Render Error #{consecutive_frontend_errors}/{FRONTEND_ERROR_THRESHOLD} "
                                    f"on {route} T+{window} (Attempt {attempt}): {e}",
                                    flush=True,
                                )

                                if consecutive_frontend_errors >= FRONTEND_ERROR_THRESHOLD:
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

                                    if is_orchestrator_managed():
                                        reason = f"{FRONTEND_ERROR_THRESHOLD} continuous frontend/render errors"
                                        print(
                                            f"🛑 [Air India] {reason}. Yielding browser slot for {COOLDOWN_SECONDS // 60}m cooldown...",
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

                                    if cooldowns_used >= MAX_COOLDOWNS_PER_RUN:
                                        print("❌ Max 30-min cooldowns reached for Air India today. Exiting cleanly.", flush=True)
                                        abort_run = True
                                        break

                                    cooldowns_used += 1
                                    sleep_30_min_circuit_breaker(
                                        f"{FRONTEND_ERROR_THRESHOLD} continuous frontend/render errors detected (Cooldown {cooldowns_used}/{MAX_COOLDOWNS_PER_RUN})."
                                    )
                                    consecutive_frontend_errors = 0
                                    browser = p.chromium.launch(headless=is_headless)
                                    break
                                elif attempt == 1:
                                    time.sleep(6)

                            except Exception as e:
                                print(f"⚠️ Warning: Air India {route} T+{window} Attempt {attempt} failed: {e}", flush=True)
                                browser = ensure_live_browser(p, browser, is_headless)
                                if attempt == 1:
                                    time.sleep(6)
                            finally:
                                if context is not None:
                                    try:
                                        context.close()
                                    except Exception:
                                        pass
                        else:
                            slot_done = True
        finally:
            try:
                if browser is not None:
                    browser.close()
            except Exception:
                pass

    if exit_code == EXIT_OK:
        write_pipeline_status("DONE", reason="Pass complete", slots_scraped=slots_scraped_this_run)
        print("🎉 Air India Database Scraping Complete!", flush=True)
    return exit_code


if __name__ == "__main__":
    sys.exit(run_airindia_scraper())