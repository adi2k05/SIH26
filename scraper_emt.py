import os
import re
import sys
import time
from datetime import datetime, timedelta

from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth

from scraper_utils import (
    ADVANCE_WINDOWS,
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
    parse_inr_prices,
    save_fare_rows,
    save_null_slot,
    setup_scraper_logging,
    should_yield,
    wait_until_condition,
    write_pipeline_status,
)

SOURCE_NAME = "EaseMyTrip"

CITY_MAP = {
    "DEL": "Delhi",
    "BOM": "Mumbai",
    "BLR": "Bengaluru",
    "HYD": "Hyderabad",
    "CCU": "Kolkata",
    "GOI": "Goa",
    "MAA": "Chennai",
    "AMD": "Ahmedabad",
}

NO_FLIGHTS_PHRASES = (
    "no flight found",
    "no flights found",
    "no flights available",
    "sorry, no flight",
    "we couldn't find any flight",
)

CARD_SELECTOR = ".main-bo-lis, .fltResult, div[id^='divFlightResult'], .flight-card"
CARRIER_FLIGHT_RE = re.compile(rf"\b({KNOWN_CARRIER_PREFIXES_REGEX})[-\s]?(\d{{2,4}})\b", re.IGNORECASE)


def ensure_live_browser(p, browser, context, is_headless: bool):
    """Returns a healthy (browser, context) pair, relaunching if Chromium disconnected."""
    try:
        if browser is not None and browser.is_connected() and context is not None:
            return browser, context
    except Exception:
        pass
    try:
        if browser is not None:
            browser.close()
    except Exception:
        pass
    print("🔄 [EMT] Browser disconnected/closed. Relaunching fresh browser...", flush=True)
    browser = p.chromium.launch(
        headless=is_headless,
        args=["--disable-blink-features=AutomationControlled"],
    )
    context = browser.new_context(viewport={"width": 1920, "height": 1080})
    return browser, context


def is_no_flights_text(body_text: str) -> bool:
    lower = (body_text or "").lower()
    return any(p in lower for p in NO_FLIGHTS_PHRASES)


def filter_and_normalize_emt_flights(
    extracted_flights: list[dict],
    origin: str,
    dest: str,
) -> list[dict]:
    """
    Validates origin/dest & alternate airports, normalizes multi-leg flight numbers,
    fixes junk airline fallbacks via carrier prefix, and deduplicates to lowest fare.
    """
    origin_code, dest_code = origin.upper(), dest.upper()
    origin_city = CITY_MAP.get(origin_code, origin_code).lower()
    dest_city = CITY_MAP.get(dest_code, dest_code).lower()

    unique: dict[tuple[str, str], dict] = {}
    for f in extracted_flights or []:
        raw_txt = f.get("card_text") or ""
        if has_alternate_airport(raw_txt, origin_code, dest_code):
            continue

        upper_txt = raw_txt.upper()
        lower_txt = raw_txt.lower()

        has_origin = bool(re.search(rf"\b{re.escape(origin_code)}\b", upper_txt)) or (origin_city in lower_txt)
        has_dest = bool(re.search(rf"\b{re.escape(dest_code)}\b", upper_txt)) or (dest_city in lower_txt)
        if not (has_origin and has_dest):
            continue

        # Validate fare (use JS numeric fare if sane, else re-parse with safe INR regex)
        fare = f.get("fare")
        try:
            fare = float(fare)
        except (TypeError, ValueError):
            fare = 0.0
        if not (1500 < fare < 75000):
            parsed_prices = parse_inr_prices(raw_txt, min_fare=1500.0, max_fare=75000.0)
            if not parsed_prices:
                continue
            fare = min(parsed_prices)

        # Extract ALL carrier flight numbers (preserves connecting legs as 6E-101/6E-202)
        fn_source = f"{f.get('flight_no') or ''}\n{raw_txt}"
        fn_matches = CARRIER_FLIGHT_RE.findall(fn_source)
        if not fn_matches:
            continue

        norm_nums = []
        for prefix, num in fn_matches:
            fn = f"{prefix.upper()}-{num}"
            if fn not in norm_nums:
                norm_nums.append(fn)
        flight_no = "/".join(norm_nums)

        dep_time = (f.get("departure_time") or "").strip()
        if not re.match(r"^\d{2}:\d{2}$", dep_time):
            times = re.findall(r"\b\d{2}:\d{2}\b", raw_txt)
            dep_time = times[0] if times else ""
        if not dep_time:
            continue

        airline = re.sub(r"Operated by|Partner", "", str(f.get("airline") or ""), flags=re.IGNORECASE).strip()
        if not airline or any(bad in airline.lower() for bad in ("unknown", "partner", "easemytrip")):
            airline = infer_airline_from_flight_no(flight_no, fallback="EaseMyTrip")

        key = (flight_no, dep_time)
        if key not in unique or fare < unique[key]["fare"]:
            unique[key] = {
                "airline": airline,
                "flight_no": flight_no,
                "departure_time": dep_time,
                "fare": fare,
            }

    return list(unique.values())


def run_emt_scraper() -> int:
    install_winerror6_hooks()
    setup_scraper_logging()

    if not has_any_pending_slots(SOURCE_NAME, TOP_20_ROUTES, ADVANCE_WINDOWS):
        print(f"⏩ {SOURCE_NAME}: All 100/100 slots already collected today. Skipping browser launch.", flush=True)
        write_pipeline_status("DONE", reason="All slots already collected today", slots_scraped=0)
        return EXIT_OK

    print("Launching EaseMyTrip Multi-Route Scraper (Dynamic Waits + Strict Hygiene + Cooperative Yield)...", flush=True)

    slots_scraped_this_run = 0
    exit_code = EXIT_OK
    abort_run = False
    is_headless = os.environ.get("HEADLESS_MODE") == "1"

    with Stealth().use_sync(sync_playwright()) as p:
        browser = p.chromium.launch(
            headless=is_headless,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(viewport={"width": 1920, "height": 1080})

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

                    # Cooperative yield check strictly between slots (after DB commit)
                    if should_yield():
                        print("🤝 [EMT] Cooperative yield requested by orchestrator. Closing cleanly...", flush=True)
                        write_pipeline_status(
                            "YIELDED",
                            reason="Cooperative yield requested by orchestrator",
                            slots_scraped=slots_scraped_this_run,
                        )
                        exit_code = EXIT_YIELDED
                        abort_run = True
                        break

                    if is_already_scraped(route, window, SOURCE_NAME):
                        print(f"⏩ EMT: {route} | T+{window} already collected today. Skipping.", flush=True)
                        continue

                    future_date_obj = datetime.now(IST) + timedelta(days=window)
                    date_str = future_date_obj.strftime("%d/%m/%Y")
                    print(f"\n--- EaseMyTrip Scraping: {route} | T+{window} Days ({date_str}) ---", flush=True)

                    for attempt in range(1, 3):
                        page = None
                        try:
                            browser, context = ensure_live_browser(p, browser, context, is_headless)
                            page = context.new_page()

                            url = (
                                f"https://flight.easemytrip.com/FlightList/Index?"
                                f"srch={origin}-{CITY_MAP[origin]}-India|{dest}-{CITY_MAP[dest]}-India|{date_str}"
                                f"&px=1-0-0&cbn=0&ar=undefined&isSplit=false&isOneway=true&isFreeFlight=false"
                            )
                            page.goto(url, wait_until="domcontentloaded", timeout=45000)

                            # Dynamic wait: resolves immediately on flight cards OR no-flights message
                            render_state = {"state": None}

                            def _check_loaded():
                                if page.locator(CARD_SELECTOR).count() > 0:
                                    render_state["state"] = "CARDS"
                                    return True
                                txt = page.evaluate("() => document.body ? document.body.innerText : ''")
                                if is_no_flights_text(txt):
                                    render_state["state"] = "EMPTY"
                                    return True
                                return False

                            if not wait_until_condition(page, _check_loaded, timeout_ms=40000, poll_ms=350):
                                raise Exception("Timeout waiting for EaseMyTrip flight list to render.")

                            if render_state["state"] == "EMPTY":
                                print(f"ℹ️ EaseMyTrip returned no flights for {route} T+{window}. Logging NULL.", flush=True)
                                save_null_slot("EaseMyTrip", route, window, SOURCE_NAME)
                                slots_scraped_this_run += 1
                                break

                            human_settle(page, 250, 450)

                            # --- DYNAMIC SCROLL LOOP (resolves early when height grows, tolerates 2 pauses) ---
                            print("Scrolling to load all lazy-rendered flight cards...", flush=True)
                            last_height = page.evaluate("document.body.scrollHeight")
                            last_count = page.locator(CARD_SELECTOR).count()
                            stagnant_scrolls = 0

                            for _ in range(30):
                                page.evaluate("window.scrollBy(0, 1200);")
                                grew = wait_until_condition(
                                    page,
                                    lambda lh=last_height, lc=last_count: (
                                        page.evaluate("document.body.scrollHeight") > lh
                                        or page.locator(CARD_SELECTOR).count() > lc
                                    ),
                                    timeout_ms=900,
                                    poll_ms=180,
                                )
                                new_height = page.evaluate("document.body.scrollHeight")
                                new_count = page.locator(CARD_SELECTOR).count()
                                if grew or new_height > last_height or new_count > last_count:
                                    last_height = new_height
                                    last_count = new_count
                                    stagnant_scrolls = 0
                                else:
                                    stagnant_scrolls += 1
                                    if stagnant_scrolls >= 2:
                                        break

                            js_extract = """() => {
                                let records = [];
                                let cards = document.querySelectorAll('.main-bo-lis, .fltResult, div[id^="divFlightResult"], .flight-card');

                                cards.forEach(card => {
                                    let cardText = card.innerText || "";
                                    if (cardText.length < 20) return;

                                    let airlineEl = card.querySelector('.tx-thme, .air-line-name, span.txt-r4, .airline-name');
                                    let rawAirline = airlineEl ? airlineEl.innerText.trim() : "";

                                    let priceEl = card.querySelector('.txt-r6, .txt-r6-n, .price');
                                    let cleanNum = 0;
                                    if (priceEl && priceEl.innerText) {
                                        let m = priceEl.innerText.match(/([\\d,]+)/);
                                        if (m) cleanNum = parseInt(m[1].replace(/,/g, ''), 10);
                                    }
                                    if (!cleanNum || isNaN(cleanNum) || cleanNum < 1500) {
                                        let pMatches = Array.from(cardText.matchAll(/(?:₹|Rs\\.?|INR)\\s*([\\d,]+)/gi))
                                            .map(m => parseInt(m[1].replace(/,/g, ''), 10))
                                            .filter(v => !isNaN(v) && v > 1500 && v < 75000);
                                        if (pMatches.length > 0) cleanNum = Math.min(...pMatches);
                                    }
                                    if (isNaN(cleanNum) || cleanNum < 1500) return;

                                    let flightEl = card.querySelector('.txt-r5');
                                    let flightNo = flightEl && flightEl.innerText
                                        ? flightEl.innerText.replace(/\\s+/g, ' ').trim()
                                        : "";

                                    let depTime = "";
                                    let timeMatches = cardText.match(/\\b(\\d{2}:\\d{2})\\b/g);
                                    if (timeMatches && timeMatches.length > 0) {
                                        depTime = timeMatches[0];
                                    }

                                    records.push({
                                        airline: rawAirline,
                                        flight_no: flightNo,
                                        departure_time: depTime,
                                        fare: cleanNum,
                                        card_text: cardText
                                    });
                                });
                                return records;
                            }"""

                            extracted_flights = page.evaluate(js_extract)
                            valid_flights = filter_and_normalize_emt_flights(extracted_flights, origin, dest)

                            if valid_flights:
                                rows = [
                                    (
                                        fl["airline"],
                                        route,
                                        window,
                                        round(fl["fare"] * 0.85, 2),
                                        round(fl["fare"] * 0.15, 2),
                                        fl["fare"],
                                        SOURCE_NAME,
                                        fl["departure_time"],
                                        fl["flight_no"],
                                    )
                                    for fl in valid_flights
                                ]
                                save_fare_rows(rows)
                                print(f"✅ Saved {len(valid_flights)} records (Attempt {attempt}).", flush=True)
                                slots_scraped_this_run += 1
                                break
                            else:
                                raise Exception("Zero valid flights extracted from DOM.")

                        except Exception as e:
                            print(f"⚠️ EMT Attempt {attempt} failed: {e}", flush=True)
                            browser, context = ensure_live_browser(p, browser, context, is_headless)
                            if attempt == 1:
                                time.sleep(4)
                        finally:
                            if page is not None:
                                try:
                                    page.close()
                                except Exception:
                                    pass

                    if not abort_run and not is_last_slot:
                        time.sleep(1.5)
        finally:
            try:
                if browser is not None:
                    browser.close()
            except Exception:
                pass

    if exit_code == EXIT_OK:
        write_pipeline_status("DONE", reason="Pass complete", slots_scraped=slots_scraped_this_run)
        print("\n🎉 EaseMyTrip Scraping Complete!", flush=True)
    return exit_code


if __name__ == "__main__":
    sys.exit(run_emt_scraper())
