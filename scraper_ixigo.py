import os
import re
import sys
import time
from datetime import datetime, timedelta

from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth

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
    save_fare_rows,
    save_null_slot,
    setup_scraper_logging,
    should_yield,
    wait_until_condition,
    write_pipeline_status,
)

SOURCE_NAME = "Ixigo"
CONSECUTIVE_FAILURE_LIMIT = 3
COOLDOWN_SECONDS = 15 * 60

CARRIER_FLIGHT_RE = re.compile(rf"\b({KNOWN_CARRIER_PREFIXES_REGEX})[-\s]?(\d{{2,4}})\b", re.IGNORECASE)

STRICT_NO_FLIGHTS_PHRASES = (
    "no flights found",
    "no flights available",
    "no results found",
    "we couldn't find any flights",
    "no flights on this date",
)


def is_no_flights_text(body_text: str, allow_sold_out: bool = False) -> bool:
    lower = (body_text or "").lower()
    if any(p in lower for p in STRICT_NO_FLIGHTS_PHRASES):
        return True
    if allow_sold_out and "sold out" in lower:
        return True
    return False


def ensure_live_browser(p, browser, is_headless: bool):
    """Returns a healthy Chromium browser, relaunching cleanly if disconnected."""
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
    print("🔄 [Ixigo] Browser disconnected/closed. Relaunching fresh browser...", flush=True)
    return p.chromium.launch(
        headless=is_headless,
        args=["--disable-blink-features=AutomationControlled"],
    )


def parse_ixigo_cards(raw_cards: list[dict], origin: str, dest: str, route: str, window: int) -> list[tuple]:
    """
    Validates & normalizes Ixigo DOM cards in Python:
    - Exact native airport-node validation + bidirectional NMI/HDO/GOX/Mopa/Noida fallback blocking
    - Multi-leg flight number preservation ('6E-101/6E-202') with real carrier prefixes
    - Canonical airline inference (no 'Unknown' rows discarded downstream)
    """
    origin_u, dest_u = origin.upper(), dest.upper()
    unique: dict[tuple[str, str], tuple] = {}

    for item in raw_cards or []:
        card_text = item.get("card_text") or ""
        if len(card_text) < 20:
            continue

        card_orig = (item.get("card_orig") or "").strip().upper()
        card_dest = (item.get("card_dest") or "").strip().upper()
        if card_orig and card_dest:
            if card_orig != origin_u or card_dest != dest_u:
                continue
        else:
            if has_alternate_airport(card_text, origin_u, dest_u):
                continue
            if "noida" in card_text.lower():
                continue
            upper_txt = card_text.upper()
            if not (
                re.search(rf"\b{re.escape(origin_u)}\b", upper_txt)
                and re.search(rf"\b{re.escape(dest_u)}\b", upper_txt)
            ):
                continue

        if has_alternate_airport(card_text, origin_u, dest_u):
            continue

        price_text = item.get("price_text") or ""
        digits = re.sub(r"[^\d]", "", price_text)
        total_fare = float(digits) if digits else 0.0
        if not (1500 < total_fare < 75000):
            parsed_prices = parse_inr_prices(card_text, min_fare=1500.0, max_fare=75000.0)
            if not parsed_prices:
                continue
            total_fare = min(parsed_prices)

        fn_matches = CARRIER_FLIGHT_RE.findall(card_text)
        if not fn_matches:
            continue
        norm_nums = []
        for prefix, num in fn_matches:
            fn = f"{prefix.upper()}-{num}"
            if fn not in norm_nums:
                norm_nums.append(fn)
        flight_no = "/".join(norm_nums)

        lines = [l.strip() for l in card_text.split("\n") if l.strip()]
        airline = ""
        for i, line in enumerate(lines[:10]):
            if CARRIER_FLIGHT_RE.search(line):
                if i > 0:
                    airline = lines[i - 1]
                break
        if not airline or any(bad in airline.lower() for bad in ("unknown", "partner", "view fares", "ixigo")):
            airline = infer_airline_from_flight_no(norm_nums[0], fallback="Ixigo")

        dep_time = (item.get("dep_time") or "").strip()
        if not re.match(r"^\d{2}:\d{2}$", dep_time):
            times = re.findall(r"\b(\d{2}:\d{2})\b", card_text)
            dep_time = times[0] if times else ""
        if not dep_time:
            continue

        key = (flight_no, dep_time)
        rec = (
            airline,
            route,
            window,
            round(total_fare * 0.85, 2),
            round(total_fare * 0.15, 2),
            total_fare,
            SOURCE_NAME,
            dep_time,
            flight_no,
        )
        if key not in unique or total_fare < unique[key][5]:
            unique[key] = rec

    return list(unique.values())


def run_ixigo_scraper() -> int:
    install_winerror6_hooks()
    setup_scraper_logging()

    if not has_any_pending_slots(SOURCE_NAME, TOP_20_ROUTES, ADVANCE_WINDOWS):
        print(f"⏩ {SOURCE_NAME}: All 100/100 slots already collected today. Skipping browser launch.", flush=True)
        write_pipeline_status("DONE", reason="All slots already collected today", slots_scraped=0)
        return EXIT_OK

    print("Launching Ixigo Scraper (Dynamic Waits + Native Fingerprint + Strict Route Filters)...", flush=True)

    is_headless = os.environ.get("HEADLESS_MODE") == "1"
    managed = is_orchestrator_managed()
    slots_scraped_this_run = 0
    consecutive_failures = 0
    exit_code = EXIT_OK
    abort_run = False

    with Stealth().use_sync(sync_playwright()) as p:
        browser = p.chromium.launch(
            headless=is_headless,
            args=["--disable-blink-features=AutomationControlled"],
        )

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

                    if should_yield():
                        print("🤝 [Ixigo] Cooperative yield requested by orchestrator. Closing cleanly...", flush=True)
                        write_pipeline_status(
                            "YIELDED",
                            reason="Cooperative yield requested by orchestrator",
                            slots_scraped=slots_scraped_this_run,
                        )
                        exit_code = EXIT_YIELDED
                        abort_run = True
                        break

                    if is_already_scraped(route, window, SOURCE_NAME):
                        print(f"⏩ Ixigo: {route} | T+{window} already collected today. Skipping.", flush=True)
                        continue

                    future_date_obj = datetime.now(IST) + timedelta(days=window)
                    date_str = future_date_obj.strftime("%d%m%Y")
                    search_url = (
                        f"https://www.ixigo.com/search/result/flight?"
                        f"from={origin}&to={dest}&date={date_str}&adults=1&children=0&infants=0&class=e"
                    )

                    print(f"\n--- Ixigo Scraping: {route} | T+{window} Days ({date_str}) ---", flush=True)

                    success = False
                    for attempt in range(1, 3):
                        context = None
                        try:
                            browser = ensure_live_browser(p, browser, is_headless)
                            context = browser.new_context(viewport={"width": 1920, "height": 1080})
                            page = context.new_page()

                            page.goto(search_url, wait_until="domcontentloaded", timeout=60000)

                            print("Waiting dynamically for flight cards to render...", flush=True)
                            render_state = {"val": None}

                            def _check_ixigo_loaded():
                                if page.locator('[data-testid="pricing"]').count() > 0:
                                    render_state["val"] = "CARDS"
                                    return True
                                txt = page.evaluate("() => document.body ? document.body.innerText : ''")
                                if is_no_flights_text(txt, allow_sold_out=False):
                                    render_state["val"] = "EMPTY"
                                    return True
                                return False

                            if not wait_until_condition(page, _check_ixigo_loaded, timeout_ms=35000, poll_ms=350):
                                raise Exception("Timeout waiting for Ixigo flights to render.")

                            if render_state["val"] == "EMPTY":
                                print(f"ℹ️ Ixigo officially returned no flights for T+{window}. Logging NULL.", flush=True)
                                save_null_slot("Ixigo", route, window, SOURCE_NAME, departure_time="TBD")
                                consecutive_failures = 0
                                slots_scraped_this_run += 1
                                success = True
                                break

                            human_settle(page, 300, 500)
                            print("Scrolling to load all flights...", flush=True)

                            js_collect = """() => {
                                let results = [];
                                let priceElements = document.querySelectorAll('[data-testid="pricing"]');
                                priceElements.forEach(priceEl => {
                                    let card = priceEl.closest(
                                        'div[class*="shadow-sm"], div[class*="border-"], div[class*="tile"], div[class*="card"]'
                                    ) || priceEl.parentElement;
                                    if (!card) return;

                                    let airportNodes = card.querySelectorAll('div[class*="timeTileList"] p[class*="body-sm"]');
                                    let cardOrig = "";
                                    let cardDest = "";
                                    if (airportNodes && airportNodes.length >= 2) {
                                        cardOrig = (airportNodes[0].innerText || "").trim().toUpperCase();
                                        cardDest = (airportNodes[airportNodes.length - 1].innerText || "").trim().toUpperCase();
                                    }

                                    let timeNode = card.querySelector('h6[class*="text-primary"], .timeTileList h6');
                                    let depTime = "";
                                    if (timeNode && /\\d{2}:\\d{2}/.test(timeNode.innerText || "")) {
                                        depTime = timeNode.innerText.match(/\\b(\\d{2}:\\d{2})\\b/)[0];
                                    }

                                    results.push({
                                        card_text: card.innerText || "",
                                        price_text: priceEl.innerText || "",
                                        card_orig: cardOrig,
                                        card_dest: cardDest,
                                        dep_time: depTime
                                    });
                                });
                                return results;
                            }"""

                            collected_by_text: dict[str, dict] = {}
                            stagnant_scrolls = 0

                            for _ in range(30):
                                batch = page.evaluate(js_collect) or []
                                prev_seen = len(collected_by_text)
                                for item in batch:
                                    txt = (item.get("card_text") or "").strip()
                                    if len(txt) >= 20 and txt not in collected_by_text:
                                        collected_by_text[txt] = item

                                if len(collected_by_text) == prev_seen:
                                    stagnant_scrolls += 1
                                    if stagnant_scrolls >= 3:
                                        break
                                else:
                                    stagnant_scrolls = 0

                                prev_y = page.evaluate("window.scrollY")
                                page.mouse.move(960, 540)
                                page.mouse.wheel(0, 1500)
                                page.keyboard.press("PageDown")
                                wait_until_condition(
                                    page,
                                    lambda py=prev_y: page.evaluate("window.scrollY") != py,
                                    timeout_ms=850,
                                    poll_ms=180,
                                )
                                human_settle(page, 250, 450)

                            route_data = parse_ixigo_cards(
                                list(collected_by_text.values()),
                                origin,
                                dest,
                                route,
                                window,
                            )

                            if route_data:
                                save_fare_rows(route_data)
                                print(f"✅ Saved {len(route_data)} verified unique records (Attempt {attempt}).", flush=True)
                                consecutive_failures = 0
                                slots_scraped_this_run += 1
                                success = True
                                break
                            else:
                                body_text = page.locator("body").inner_text()
                                if is_no_flights_text(body_text, allow_sold_out=True):
                                    print(f"ℹ️ Ixigo returned no available flights for T+{window}. Logging NULL.", flush=True)
                                    save_null_slot("Ixigo", route, window, SOURCE_NAME, departure_time="TBD")
                                    consecutive_failures = 0
                                    slots_scraped_this_run += 1
                                    success = True
                                    break
                                raise Exception("Zero valid flights extracted.")

                        except Exception as e:
                            print(f"⚠️ Ixigo Attempt {attempt} failed: {e}", flush=True)
                            browser = ensure_live_browser(p, browser, is_headless)
                            if attempt == 1:
                                time.sleep(4)
                            else:
                                consecutive_failures += 1
                        finally:
                            if context is not None:
                                try:
                                    context.close()
                                except Exception:
                                    pass

                    if not success and consecutive_failures >= CONSECUTIVE_FAILURE_LIMIT and managed:
                        reason = f"{consecutive_failures} consecutive slot failures on Ixigo"
                        print(
                            f"🛑 [Ixigo] {reason}. Yielding browser slot for {COOLDOWN_SECONDS // 60}m cooldown...",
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

                    if not abort_run and not is_last_slot:
                        time.sleep(2.0)
        finally:
            try:
                if browser is not None:
                    browser.close()
            except Exception:
                pass

    if exit_code == EXIT_OK:
        write_pipeline_status("DONE", reason="Pass complete", slots_scraped=slots_scraped_this_run)
        print("\n🎉 Ixigo Scraping Complete!", flush=True)
    return exit_code


if __name__ == "__main__":
    sys.exit(run_ixigo_scraper())
