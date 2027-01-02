import os
import re
import sys
import time
from datetime import datetime, timedelta

from playwright.sync_api import sync_playwright

from scraper_utils import (
    ADVANCE_WINDOWS,
    EXIT_OK,
    EXIT_YIELDED,
    IST,
    SELECT_ALL_KEY,
    TOP_20_ROUTES,
    dismiss_optional_element,
    has_any_pending_slots,
    human_settle,
    install_winerror6_hooks,
    is_already_scraped,
    matches_strict_route,
    parse_inr_prices,
    save_fare_rows,
    save_null_slot,
    setup_scraper_logging,
    should_yield,
    wait_until_condition,
    write_pipeline_status,
)

SOURCE_NAME = "Akasa Direct"
# Akasa Air operates out of Manohar International (GOX), not Dabolim (GOI).
UNSUPPORTED_AKASA_ROUTES = {"DEL-GOI", "BOM-GOI"}

STRICT_NO_FLIGHTS_PHRASES = (
    "no flights found",
    "no flights available",
    "try a different date",
    "we couldn't find any flights",
    "no flights on this date",
)


def is_no_flights_page(page, allow_sold_out: bool = False) -> bool:
    """
    Detects Akasa's genuine 'No flights found / Try a different date' state.
    Does NOT misclassify a full flight list as empty just because one flight says 'Sold out'.
    """
    try:
        if page.locator(
            'section[aria-label*="No flights found" i], '
            'img[alt="no flights icon" i], '
            'h3:has-text("No flights found")'
        ).count() > 0:
            return True
    except Exception:
        pass

    try:
        lower_body = page.locator("body").inner_text().lower()
        if any(phrase in lower_body for phrase in STRICT_NO_FLIGHTS_PHRASES):
            return True
        if allow_sold_out and "sold out" in lower_body:
            return True
    except Exception:
        pass
    return False


def is_dead_context_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(
        marker in msg
        for marker in (
            "target page, context or browser has been closed",
            "browser has been closed",
            "connection closed",
            "target closed",
        )
    )


def launch_akasa_browser(p, user_data_dir: str):
    return p.chromium.launch_persistent_context(
        user_data_dir=user_data_dir,
        channel="chrome",
        headless=True,
        viewport={"width": 1920, "height": 1080},
        args=["--disable-blink-features=AutomationControlled", "--start-maximized"],
        ignore_default_args=["--enable-automation"],
    )


def click_iata_dropdown_item(page, iata: str, timeout_ms: int = 6000) -> bool:
    """Dynamically polls until the exact IATA option appears in Akasa's dropdown, then clicks it."""
    def _try_click():
        return bool(
            page.evaluate(
                """(code) => {
                    let els = Array.from(document.querySelectorAll('*')).filter(
                        e => e.textContent.trim() === code && e.children.length === 0 && e.offsetParent !== null
                    );
                    for (let e of els) {
                        if (e.closest('div, ul, li')) {
                            e.click();
                            return true;
                        }
                    }
                    return false;
                }""",
                iata,
            )
        )

    return wait_until_condition(page, _try_click, timeout_ms=timeout_ms, poll_ms=150)


def parse_akasa_fallback_blocks(body_text: str) -> list[dict]:
    valid_flights = []
    if not body_text:
        return valid_flights
    blocks = re.split(r"(?=(?:QP\s*\d{3,4}))", body_text, flags=re.IGNORECASE)
    for block in blocks:
        fl_matches = re.findall(r"\bQP\s*(\d{3,4})\b", block[:350], flags=re.IGNORECASE)
        if not fl_matches:
            continue
        norm_nums = []
        for num in fl_matches:
            fn = f"QP-{num}"
            if fn not in norm_nums:
                norm_nums.append(fn)
        fl_no = "/".join(norm_nums)

        times = re.findall(r"\b\d{2}:\d{2}\b", block[:350])
        dep_time = times[0] if times else ""

        valid_prices = parse_inr_prices(block[:350], min_fare=1500.0, max_fare=75000.0)
        if fl_no and dep_time and valid_prices:
            valid_flights.append({
                "flight_no": fl_no,
                "departure_time": dep_time,
                "fare": min(valid_prices),
                "raw_text": block[:350],
            })
    return valid_flights


def run_akasa_scraper() -> int:
    install_winerror6_hooks()
    setup_scraper_logging()

    for route in TOP_20_ROUTES:
        if route in UNSUPPORTED_AKASA_ROUTES:
            for window in ADVANCE_WINDOWS:
                if not is_already_scraped(route, window, SOURCE_NAME):
                    print(
                        f"ℹ️ {route} T+{window} is unsupported by Akasa (operates at GOX, not GOI). Logging NULL.",
                        flush=True,
                    )
                    save_null_slot("Akasa Air", route, window, SOURCE_NAME)

    if not has_any_pending_slots(
        SOURCE_NAME,
        TOP_20_ROUTES,
        ADVANCE_WINDOWS,
        exclude_routes=UNSUPPORTED_AKASA_ROUTES,
    ):
        print(f"⏩ {SOURCE_NAME}: All 100/100 slots already collected today. Skipping browser launch.", flush=True)
        write_pipeline_status("DONE", reason="All slots already collected today", slots_scraped=0)
        return EXIT_OK

    print("Launching Akasa Air Scraper (Dynamic Waits + Resilient Extraction + Cooperative Yield)...", flush=True)

    user_data_dir = os.path.join(os.getcwd(), "akasa_browser_profile")
    slots_scraped_this_run = 0
    exit_code = EXIT_OK
    abort_run = False

    with sync_playwright() as p:
        context = launch_akasa_browser(p, user_data_dir)
        page = context.pages[0] if context.pages else context.new_page()

        try:
            for route_idx, route in enumerate(TOP_20_ROUTES):
                if abort_run:
                    break
                if route in UNSUPPORTED_AKASA_ROUTES:
                    continue

                origin, dest = route.split("-")
                is_last_route = (route_idx == len(TOP_20_ROUTES) - 1)

                for win_idx, window in enumerate(ADVANCE_WINDOWS):
                    if abort_run:
                        break
                    is_last_slot = is_last_route and (win_idx == len(ADVANCE_WINDOWS) - 1)

                    if should_yield():
                        print("🤝 [Akasa] Cooperative yield requested by orchestrator. Closing cleanly...", flush=True)
                        write_pipeline_status(
                            "YIELDED",
                            reason="Cooperative yield requested by orchestrator",
                            slots_scraped=slots_scraped_this_run,
                        )
                        exit_code = EXIT_YIELDED
                        abort_run = True
                        break

                    if is_already_scraped(route, window, SOURCE_NAME):
                        print(f"⏩ Akasa: {route} | T+{window} already collected today. Skipping.", flush=True)
                        continue

                    future_date_obj = datetime.now(IST) + timedelta(days=window)
                    print(f"\n--- Akasa Scraping: {route} | T+{window} Days ---", flush=True)

                    for attempt in range(1, 3):
                        try:
                            page.goto("https://www.akasaair.com/", wait_until="domcontentloaded", timeout=45000)

                            page.locator("#From").wait_for(state="visible", timeout=15000)
                            human_settle(page, 200, 380)

                            dismiss_optional_element(
                                page,
                                "button:has-text('Accept'), button:has-text('Got it'), button[aria-label='Close']",
                                timeout_ms=1000,
                            )

                            # --- ORIGIN SELECTION (Dynamic dropdown wait) ---
                            loc_from = page.locator("#From")
                            loc_from.click(force=True)
                            human_settle(page, 120, 220)
                            page.keyboard.press(SELECT_ALL_KEY)
                            page.keyboard.press("Backspace")
                            human_settle(page, 120, 220)
                            page.keyboard.type(origin, delay=120)

                            if not click_iata_dropdown_item(page, origin, timeout_ms=6000):
                                raise Exception(f"Origin {origin} dropdown item not found.")
                            human_settle(page, 250, 450)

                            # --- DESTINATION SELECTION (Dynamic dropdown wait) ---
                            loc_to = page.locator("#To")
                            loc_to.click(force=True)
                            human_settle(page, 120, 220)
                            page.keyboard.press(SELECT_ALL_KEY)
                            page.keyboard.press("Backspace")
                            page.keyboard.type(dest, delay=120)

                            if not click_iata_dropdown_item(page, dest, timeout_ms=6000):
                                raise Exception(f"Destination {dest} dropdown item not found.")
                            human_settle(page, 250, 450)

                            # --- DATE PICKER SLIDER (Dynamic calendar wait) ---
                            page.get_by_placeholder(re.compile(r"Departure date", re.I)).click(force=True)
                            page.locator(".react-datepicker__current-month").first.wait_for(state="visible", timeout=5000)
                            human_settle(page, 150, 280)

                            target_month_year = future_date_obj.strftime("%B %Y")
                            target_day = str(int(future_date_obj.strftime("%d")))

                            for _ in range(6):
                                displayed_months = [
                                    m.strip() for m in page.locator(".react-datepicker__current-month").all_inner_texts()
                                ]
                                if any(target_month_year in m for m in displayed_months):
                                    break

                                prev_months = list(displayed_months)
                                try:
                                    page.locator(
                                        'button.react-datepicker__navigation--next, button[aria-label="Next Month"]'
                                    ).first.click(timeout=2000)
                                except Exception:
                                    page.evaluate("""() => {
                                        let nextBtn = document.querySelector(
                                            'button.react-datepicker__navigation--next, button[aria-label="Next Month"]'
                                        );
                                        if (nextBtn) nextBtn.click();
                                    }""")
                                wait_until_condition(
                                    page,
                                    lambda prev=prev_months: [
                                        m.strip() for m in page.locator(".react-datepicker__current-month").all_inner_texts()
                                    ] != prev,
                                    timeout_ms=2500,
                                    poll_ms=120,
                                )
                                human_settle(page, 120, 220)

                            js_click_logic = f"""
                            () => {{
                                let targetDay = '{target_day}';
                                let targetMonth = '{future_date_obj.strftime("%B")}';
                                let targetYear = '{future_date_obj.year}';

                                let regex = new RegExp(targetMonth + ' ' + targetDay + '(st|nd|rd|th)?,?\\\\s+' + targetYear, 'i');
                                let cells = document.querySelectorAll('.react-datepicker__day:not(.react-datepicker__day--outside-month)');

                                for (let c of cells) {{
                                    let aria = c.getAttribute('aria-label') || '';
                                    if (regex.test(aria)) {{
                                        c.click();
                                        return true;
                                    }}

                                    if (aria.includes(targetMonth) && aria.includes(targetYear)) {{
                                        let textLines = c.innerText.trim().split('\\n');
                                        if (textLines[0].trim() === targetDay) {{
                                            c.click();
                                            return true;
                                        }}
                                    }}
                                }}
                                return false;
                            }}
                            """
                            if not page.evaluate(js_click_logic):
                                raise Exception(f"Failed to find or click date: {target_day} {target_month_year}")

                            human_settle(page, 200, 380)
                            page.get_by_text("Search Flights").first.click(force=True)

                            flights_loaded = False
                            wait_deadline = time.monotonic() + 30.0
                            while time.monotonic() < wait_deadline:
                                try:
                                    card_count = page.locator(
                                        'div[id*="destinationsAccordion"], '
                                        'div[data-testid*="destinationsAccordion"], '
                                        'div[aria-label="flight card"]'
                                    ).count()
                                    if card_count > 0:
                                        flights_loaded = True
                                        break

                                    if is_no_flights_page(page, allow_sold_out=False):
                                        save_null_slot("Akasa Air", route, window, SOURCE_NAME)
                                        print(f"ℹ️ Akasa officially returned no flights for T+{window}. Logging NULL.", flush=True)
                                        slots_scraped_this_run += 1
                                        flights_loaded = "EMPTY"
                                        break

                                    body_text = page.locator("body").inner_text()
                                    if re.search(r"\bQP\s*\d{3,4}\b", body_text, re.IGNORECASE):
                                        flights_loaded = True
                                        break
                                except Exception:
                                    pass
                                page.wait_for_timeout(500)

                            if not flights_loaded:
                                raise Exception("Flight results failed to render.")

                            if flights_loaded == "EMPTY":
                                break

                            wait_until_condition(
                                page,
                                lambda: bool(
                                    page.evaluate(
                                        """() => {
                                            let cards = document.querySelectorAll(
                                                'div[id*="destinationsAccordion"], div[data-testid*="destinationsAccordion"]'
                                            );
                                            for (let c of cards) {
                                                let t = c.innerText || '';
                                                if (/(?:₹|Rs\\.?)\\s*[\\d,]+/i.test(t)) return true;
                                            }
                                            return false;
                                        }"""
                                    )
                                ),
                                timeout_ms=3000,
                                poll_ms=200,
                            )
                            human_settle(page, 200, 350)

                            final_flights = []
                            confirmed_empty = False
                            for extract_retry in range(2):
                                if is_no_flights_page(page, allow_sold_out=False):
                                    save_null_slot("Akasa Air", route, window, SOURCE_NAME)
                                    print(f"ℹ️ Akasa officially returned no flights for T+{window}. Logging NULL.", flush=True)
                                    slots_scraped_this_run += 1
                                    confirmed_empty = True
                                    break

                                valid_flights = page.evaluate("""() => {
                                    let records = [];
                                    let cards = Array.from(document.querySelectorAll(
                                        'div[id*="destinationsAccordion"], div[data-testid*="destinationsAccordion"]'
                                    ));

                                    cards.forEach(card => {
                                        let text = card.innerText || "";
                                        let flMatches = Array.from(text.matchAll(/\\bQP\\s*(\\d{3,4})\\b/gi));
                                        if (flMatches.length === 0) return;

                                        let normNums = [];
                                        flMatches.forEach(m => {
                                            let fn = "QP-" + m[1];
                                            if (!normNums.includes(fn)) normNums.push(fn);
                                        });
                                        let flightNo = normNums.join("/");

                                        let timeMatches = text.match(/\\b\\d{2}:\\d{2}\\b/g) || [];
                                        let depTime = timeMatches.length > 0 ? timeMatches[0] : "";

                                        let priceMatches = Array.from(text.matchAll(/(?:₹|Rs\\.?)\\s*([\\d,]+)/gi));
                                        let cleanPrices = priceMatches
                                            .map(m => parseInt(m[1].replace(/,/g, ''), 10))
                                            .filter(p => !isNaN(p) && p > 1500 && p < 75000);

                                        if (flightNo && depTime && cleanPrices.length > 0) {
                                            records.push({
                                                flight_no: flightNo,
                                                departure_time: depTime,
                                                fare: Math.min(...cleanPrices),
                                                raw_text: text
                                            });
                                        }
                                    });
                                    return records;
                                }""")

                                if not valid_flights:
                                    body_text = page.locator("body").inner_text()
                                    valid_flights = parse_akasa_fallback_blocks(body_text)

                                matched_flights = [
                                    r for r in valid_flights
                                    if matches_strict_route(r.get("raw_text", ""), origin, dest, max_chars=400)
                                ]
                                discarded = len(valid_flights) - len(matched_flights)
                                if discarded > 0:
                                    print(f"🧹 Discarded {discarded} off-route record(s) not matching {origin}->{dest}.", flush=True)

                                unique = {}
                                for r in matched_flights:
                                    key = f"{r['flight_no']}_{r['departure_time']}"
                                    if key not in unique or r["fare"] < unique[key]["fare"]:
                                        unique[key] = r
                                final_flights = list(unique.values())

                                if final_flights:
                                    break
                                elif is_no_flights_page(page, allow_sold_out=True):
                                    save_null_slot("Akasa Air", route, window, SOURCE_NAME)
                                    print(f"ℹ️ Akasa all flights sold out / empty for T+{window}. Logging NULL.", flush=True)
                                    slots_scraped_this_run += 1
                                    confirmed_empty = True
                                    break
                                elif extract_retry == 0:
                                    print("⚠️ Zero valid flights extracted. Reloading page once to retry...", flush=True)
                                    page.reload(wait_until="domcontentloaded", timeout=45000)
                                    wait_until_condition(
                                        page,
                                        lambda: (
                                            page.locator(
                                                'div[id*="destinationsAccordion"], div[data-testid*="destinationsAccordion"]'
                                            ).count() > 0
                                            or is_no_flights_page(page, allow_sold_out=False)
                                        ),
                                        timeout_ms=12000,
                                        poll_ms=400,
                                    )
                                    human_settle(page, 250, 450)

                            if confirmed_empty:
                                break

                            if final_flights:
                                rows = [
                                    (
                                        "Akasa Air",
                                        route,
                                        window,
                                        round(f["fare"] * 0.85, 2),
                                        round(f["fare"] * 0.15, 2),
                                        f["fare"],
                                        SOURCE_NAME,
                                        f["departure_time"],
                                        f["flight_no"],
                                    )
                                    for f in final_flights
                                ]
                                save_fare_rows(rows)
                                print(f"✅ Saved {len(final_flights)} direct records (Attempt {attempt}).", flush=True)
                                slots_scraped_this_run += 1
                                break
                            else:
                                raise Exception("Zero valid flights extracted from card texts.")

                        except Exception as e:
                            print(f"⚠️ Akasa Attempt {attempt} failed: {e}", flush=True)
                            if is_dead_context_error(e):
                                print("🔄 [Akasa] Browser context closed unexpectedly. Relaunching...", flush=True)
                                try:
                                    context.close()
                                except Exception:
                                    pass
                                time.sleep(2)
                                context = launch_akasa_browser(p, user_data_dir)
                                page = context.pages[0] if context.pages else context.new_page()
                            elif attempt == 1:
                                time.sleep(4)

                    if not abort_run and not is_last_slot:
                        time.sleep(1.5)
        finally:
            try:
                context.close()
            except Exception:
                pass

    if exit_code == EXIT_OK:
        write_pipeline_status("DONE", reason="Pass complete", slots_scraped=slots_scraped_this_run)
        print("\n🎉 Akasa Multi-Route Scraping Complete!", flush=True)
    return exit_code


if __name__ == "__main__":
    sys.exit(run_akasa_scraper())