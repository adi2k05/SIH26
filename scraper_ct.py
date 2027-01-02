import os
import random
import re
import sys
import time
import traceback
import urllib.parse
from datetime import datetime, timedelta

from playwright.sync_api import sync_playwright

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

SOURCE_NAME = "Cleartrip"
ROTATE_EVERY_SCRAPES = 30  # Proactive profile rotation for clean session cookies

# Cleartrip IP-level token bucket (~40-45 capacity, slow ~4-5 min/token refill).
# In managed overnight mode, scrape a 36-slot burst then yield for ~2.5h so other
# scrapers use the slot while the bucket refills cleanly back to full capacity.
MANAGED_BURST_SLOTS = int(os.environ.get("CT_BURST_LIMIT", "36"))
BURST_REFILL_COOLDOWN_SECONDS = int(os.environ.get("CT_COOLDOWN_SECONDS", str(150 * 60)))
BLOCKED_REFILL_COOLDOWN_SECONDS = int(os.environ.get("CT_BLOCK_COOLDOWN_SECONDS", str(90 * 60)))
CONSECUTIVE_BLOCK_THRESHOLD = 2

CITY_MAP = {
    "DEL": "New Delhi",
    "BOM": "Mumbai",
    "BLR": "Bangalore",
    "HYD": "Hyderabad",
    "CCU": "Kolkata",
    "GOI": "Goa",
    "MAA": "Chennai",
    "AMD": "Ahmedabad",
}

KNOWN_CARRIER_NAMES = (
    "Air India Express",
    "Air India",
    "IndiGo",
    "Akasa Air",
    "Akasa",
    "SpiceJet",
    "Vistara",
    "Alliance Air",
    "Star Air",
    "Fly91",
)

NO_FLIGHTS_PHRASES = (
    "no flights found",
    "no flights available",
    "we couldn't find any flights",
    "no direct or connecting flights",
)

CARRIER_FLIGHT_RE = re.compile(rf"\b({KNOWN_CARRIER_PREFIXES_REGEX})[-\s]?(\d{{2,4}})\b", re.IGNORECASE)


def launch_cleartrip_browser(p, user_data_dir: str):
    """Launches a persistent Chrome context for Cleartrip."""
    is_headless = os.environ.get("HEADLESS_MODE") == "1"
    return p.chromium.launch_persistent_context(
        user_data_dir=user_data_dir,
        channel="chrome",
        headless=is_headless,
        viewport={"width": 1920, "height": 1080},
        args=["--disable-blink-features=AutomationControlled", "--start-maximized"],
        ignore_default_args=["--enable-automation"],
    )


def rotate_cleartrip_session(p, context, user_data_dir: str, reason: str):
    """Closes current browser, purges profile folder, and launches a clean session."""
    print(f"🔄 {reason} Rotating Cleartrip profile...", flush=True)
    try:
        context.close()
    except Exception:
        pass
    time.sleep(2.0)
    reset_profile_directory(user_data_dir, label="Cleartrip")
    time.sleep(2.0)
    return launch_cleartrip_browser(p, user_data_dir)


def is_no_flights_text(body_text: str) -> bool:
    lower = (body_text or "").lower()
    return any(p in lower for p in NO_FLIGHTS_PHRASES)


def parse_cleartrip_cards(
    raw_texts: list[str],
    origin: str,
    dest: str,
    route: str,
    window: int,
) -> list[tuple]:
    """
    Parses Cleartrip card texts with strict alternate-airport blocking,
    known-carrier flight-number matching (preventing 'Rs 4500' -> 'RS-4500'),
    multi-leg '/' tagging, canonical airline inference, and safe INR price extraction.
    """
    origin_u, dest_u = origin.upper(), dest.upper()
    origin_city = CITY_MAP.get(origin_u, origin_u).lower()
    dest_city = CITY_MAP.get(dest_u, dest_u).lower()

    unique: dict[tuple[str, str], tuple] = {}

    for raw_text in raw_texts or []:
        if not raw_text or len(raw_text) < 30:
            continue

        if has_alternate_airport(raw_text, origin_u, dest_u):
            continue

        upper_txt = raw_text.upper()
        lower_txt = raw_text.lower()

        has_any_iata = bool(re.search(r"\b(?:DEL|BOM|BLR|HYD|CCU|GOI|MAA|AMD|PNQ|JAI|COK)\b", upper_txt))
        if has_any_iata:
            has_orig = bool(re.search(rf"\b{re.escape(origin_u)}\b", upper_txt)) or (origin_city in lower_txt)
            has_dest = bool(re.search(rf"\b{re.escape(dest_u)}\b", upper_txt)) or (dest_city in lower_txt)
            if not (has_orig and has_dest):
                continue

        prices = parse_inr_prices(raw_text, min_fare=1500.0, max_fare=75000.0)
        if not prices:
            continue
        total_fare = min(prices)

        fn_matches = CARRIER_FLIGHT_RE.findall(raw_text)
        if fn_matches:
            norm_nums = []
            for prefix, num in fn_matches:
                fn = f"{prefix.upper()}-{num}"
                if fn not in norm_nums:
                    norm_nums.append(fn)
            flight_no = "/".join(norm_nums)
        else:
            flight_no = ""

        lines = [line.strip() for line in raw_text.split("\n") if line.strip()]
        airline_name = ""
        for line in lines[:8]:
            for carrier in KNOWN_CARRIER_NAMES:
                if carrier.lower() in line.lower():
                    airline_name = "Akasa Air" if carrier == "Akasa" else ("Air India" if carrier == "Vistara" else carrier)
                    break
            if airline_name:
                break

        if not airline_name and flight_no:
            airline_name = infer_airline_from_flight_no(flight_no, fallback="")
        if not airline_name:
            continue

        time_matches = re.findall(r"\b\d{2}:\d{2}\b", raw_text)
        dep_time = time_matches[0] if time_matches else ""

        if not flight_no:
            if not dep_time:
                continue
            flight_no = f"CT-{dep_time.replace(':', '')}"

        key = (flight_no, dep_time)
        rec = (
            airline_name,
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


def run_cmt_pipeline_scraper() -> int:
    install_winerror6_hooks()
    setup_scraper_logging()

    if not has_any_pending_slots(SOURCE_NAME, TOP_20_ROUTES, ADVANCE_WINDOWS):
        print(f"⏩ {SOURCE_NAME}: All 100/100 slots already collected today. Skipping browser launch.", flush=True)
        write_pipeline_status("DONE", reason="All slots already collected today", slots_scraped=0)
        return EXIT_OK

    managed = is_orchestrator_managed()
    print(
        f"Launching Cleartrip Pipeline Scraper "
        f"(Dynamic Waits + Profile Rotation/{ROTATE_EVERY_SCRAPES}"
        f"{f' + Burst Limit/{MANAGED_BURST_SLOTS}' if managed else ''})...",
        flush=True,
    )

    user_data_dir = os.path.join(os.getcwd(), "cleartrip_browser_profile")
    scrapes_since_reset = 0
    slots_scraped_this_run = 0
    consecutive_failures = 0
    exit_code = EXIT_OK
    abort_run = False

    with sync_playwright() as p:
        context = launch_cleartrip_browser(p, user_data_dir)

        try:
            for route_idx, route in enumerate(TOP_20_ROUTES):
                if abort_run:
                    break
                origin, dest = route.split("-")
                is_last_route = (route_idx == len(TOP_20_ROUTES) - 1)

                all_done = all(is_already_scraped(route, w, SOURCE_NAME) for w in ADVANCE_WINDOWS)
                if all_done:
                    print(f"\n⏩ Route {route} completely skipped (already collected today). Moving immediately to next.", flush=True)
                    continue

                print("\n==================================================", flush=True)
                print(f"🛫 STARTING ROUTE [{route_idx + 1}/20]: {route}", flush=True)
                print("==================================================", flush=True)

                scraped_any_window = False

                for win_idx, window in enumerate(ADVANCE_WINDOWS):
                    if abort_run:
                        break
                    is_last_window = (win_idx == len(ADVANCE_WINDOWS) - 1)

                    if should_yield():
                        print("🤝 [Cleartrip] Cooperative yield requested by orchestrator. Closing cleanly...", flush=True)
                        write_pipeline_status(
                            "YIELDED",
                            reason="Cooperative yield requested by orchestrator",
                            slots_scraped=slots_scraped_this_run,
                        )
                        exit_code = EXIT_YIELDED
                        abort_run = True
                        break

                    if is_already_scraped(route, window, SOURCE_NAME):
                        print(f"⏩ Cleartrip: {route} | T+{window} already collected today. Skipping.", flush=True)
                        continue

                    if managed and slots_scraped_this_run >= MANAGED_BURST_SLOTS:
                        reason = f"Completed proactive {slots_scraped_this_run}-slot burst; resting for IP bucket refill"
                        print(
                            f"⏳ [Cleartrip] {reason} ({BURST_REFILL_COOLDOWN_SECONDS // 60}m cooldown)...",
                            flush=True,
                        )
                        try:
                            context.close()
                        except Exception:
                            pass
                        time.sleep(2.0)
                        reset_profile_directory(user_data_dir, label="Cleartrip")
                        write_pipeline_status(
                            "COOLDOWN",
                            cooldown_seconds=BURST_REFILL_COOLDOWN_SECONDS,
                            reason=reason,
                            slots_scraped=slots_scraped_this_run,
                        )
                        exit_code = EXIT_COOLDOWN
                        abort_run = True
                        break

                    if scrapes_since_reset >= ROTATE_EVERY_SCRAPES:
                        context = rotate_cleartrip_session(
                            p,
                            context,
                            user_data_dir,
                            f"Reached {scrapes_since_reset} scrapes on current profile.",
                        )
                        scrapes_since_reset = 0

                    scraped_any_window = True
                    future_date_obj = datetime.now(IST) + timedelta(days=window)
                    date_str = future_date_obj.strftime("%d/%m/%Y")

                    origin_name = CITY_MAP.get(origin, origin)
                    dest_name = CITY_MAP.get(dest, dest)

                    origin_encoded = urllib.parse.quote(f"{origin} - {origin_name}, IN", safe=",")
                    dest_encoded = urllib.parse.quote(f"{dest} - {dest_name}, IN", safe=",")

                    print(f"\n--- Cleartrip Scraping: {route} | T+{window} Days ({date_str}) ---", flush=True)

                    success = False
                    for attempt in range(1, 3):
                        page = context.pages[0] if context.pages else context.new_page()

                        try:
                            scrapes_since_reset += 1
                            url = (
                                f"https://www.cleartrip.com/flights/results?"
                                f"adults=1&childs=0&infants=0&class=Economy&depart_date={date_str}"
                                f"&from={origin}&to={dest}&intl=n&origin={origin_encoded}&destination={dest_encoded}"
                            )

                            page.goto(url, wait_until="domcontentloaded", timeout=45000)

                            render_state = {"val": None}

                            def _check_ct_loaded():
                                if page.locator('button:has-text("Book")').count() > 0:
                                    render_state["val"] = "CARDS"
                                    return True
                                txt = page.evaluate("() => document.body ? document.body.innerText : ''")
                                if is_no_flights_text(txt):
                                    render_state["val"] = "EMPTY"
                                    return True
                                return False

                            if not wait_until_condition(page, _check_ct_loaded, timeout_ms=25000, poll_ms=350):
                                raise Exception("Timeout waiting for Cleartrip flight cards (rate-limit bucket may be empty).")

                            if render_state["val"] == "EMPTY":
                                print(f"ℹ️ Cleartrip returned no flights for {route} T+{window}. Logging NULL.", flush=True)
                                save_null_slot("Cleartrip", route, window, SOURCE_NAME)
                                consecutive_failures = 0
                                slots_scraped_this_run += 1
                                success = True
                                break

                            wait_until_condition(
                                page,
                                lambda: "₹" in (page.evaluate("() => document.body ? document.body.innerText : ''") or ""),
                                timeout_ms=2500,
                                poll_ms=200,
                            )
                            human_settle(page, 250, 450)

                            try:
                                before_count = page.locator('button:has-text("Book")').count()
                                pill_clicked = page.evaluate("""() => {
                                    let svgs = Array.from(document.querySelectorAll('svg'));
                                    for (let svg of svgs) {
                                        let curr = svg;
                                        for (let i = 0; i < 3; i++) {
                                            if (curr.parentElement) {
                                                curr = curr.parentElement;
                                                let txt = (curr.innerText || '').trim();
                                                if (txt.includes('Non-stop') && txt.length <= 15) {
                                                    svg.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, view: window }));
                                                    return true;
                                                }
                                            }
                                        }
                                    }
                                    return false;
                                }""")
                                if pill_clicked:
                                    wait_until_condition(
                                        page,
                                        lambda bc=before_count: page.locator('button:has-text("Book")').count() != bc,
                                        timeout_ms=3000,
                                        poll_ms=250,
                                    )
                                    human_settle(page, 250, 450)
                            except Exception:
                                pass

                            print("Scrolling to load all virtual flight cards...", flush=True)
                            collected_raw_cards: list[str] = []
                            seen_raw_set: set[str] = set()

                            scroll_attempts = 0
                            max_scrolls = 30
                            stagnant_scrolls = 0

                            while scroll_attempts < max_scrolls:
                                raw_flight_texts = page.evaluate("""() => {
                                    const buttons = Array.from(document.querySelectorAll('button')).filter(
                                        b => b.innerText && b.innerText.includes('Book')
                                    );
                                    return buttons.map(btn => {
                                        let card = btn.closest('div[class*="flight"]')
                                            || btn.parentElement?.parentElement?.parentElement?.parentElement;
                                        return card ? card.innerText : "";
                                    });
                                }""")

                                new_cards_found = False
                                for raw_text in raw_flight_texts:
                                    if not raw_text or len(raw_text) < 30:
                                        continue
                                    norm_blob = raw_text.strip()
                                    if norm_blob not in seen_raw_set:
                                        seen_raw_set.add(norm_blob)
                                        collected_raw_cards.append(norm_blob)
                                        new_cards_found = True

                                if not new_cards_found:
                                    stagnant_scrolls += 1
                                    if stagnant_scrolls >= 4:
                                        break
                                else:
                                    stagnant_scrolls = 0

                                prev_scroll_y = page.evaluate("window.scrollY")
                                page.mouse.move(960, 540)
                                page.mouse.wheel(0, 1200)
                                wait_until_condition(
                                    page,
                                    lambda py=prev_scroll_y: page.evaluate("window.scrollY") != py,
                                    timeout_ms=900,
                                    poll_ms=200,
                                )
                                human_settle(page, 350, 600)
                                scroll_attempts += 1

                            flight_records = parse_cleartrip_cards(collected_raw_cards, origin, dest, route, window)

                            if flight_records:
                                save_fare_rows(flight_records)
                                print(f"✅ Saved {len(flight_records)} records (Attempt {attempt}).", flush=True)
                                consecutive_failures = 0
                                slots_scraped_this_run += 1
                                success = True
                                break
                            else:
                                raise Exception("Zero valid fare records parsed from card texts.")

                        except Exception as e:
                            print(f"⚠️ Cleartrip Attempt {attempt} failed: {e}", flush=True)
                            if attempt == 1:
                                context = rotate_cleartrip_session(
                                    p,
                                    context,
                                    user_data_dir,
                                    "Timeout or possible rate-limit bucket exhaustion.",
                                )
                                scrapes_since_reset = 0
                            else:
                                consecutive_failures += 1

                    if not success and consecutive_failures >= CONSECUTIVE_BLOCK_THRESHOLD and managed:
                        reason = f"IP bucket likely exhausted ({consecutive_failures} consecutive failed slots after profile reset)"
                        print(
                            f"🛑 [Cleartrip] {reason}. Yielding browser slot for {BLOCKED_REFILL_COOLDOWN_SECONDS // 60}m refill...",
                            flush=True,
                        )
                        try:
                            context.close()
                        except Exception:
                            pass
                        time.sleep(2.0)
                        reset_profile_directory(user_data_dir, label="Cleartrip")
                        write_pipeline_status(
                            "COOLDOWN",
                            cooldown_seconds=BLOCKED_REFILL_COOLDOWN_SECONDS,
                            reason=reason,
                            slots_scraped=slots_scraped_this_run,
                        )
                        exit_code = EXIT_COOLDOWN
                        abort_run = True
                        break

                    if success and not abort_run and not is_last_window:
                        jitter = random.uniform(3.5, 6.0)
                        print(f"⏳ Cooling down for {round(jitter, 1)}s...", flush=True)
                        time.sleep(jitter)

                if scraped_any_window and not abort_run and not is_last_route:
                    route_jitter = random.uniform(6.0, 11.0)
                    print(f"\n⏳ Route complete. Cooling down for {round(route_jitter, 1)}s before next route...", flush=True)
                    time.sleep(route_jitter)

        except Exception as e:
            print(f"❌ Batch Scrape failed. Exception: {e}", flush=True)
            traceback.print_exc()
        finally:
            try:
                context.close()
            except Exception:
                pass

    if exit_code == EXIT_OK:
        write_pipeline_status("DONE", reason="Pass complete", slots_scraped=slots_scraped_this_run)
        print("\n🎉 Cleartrip Pipeline Scraping Complete!", flush=True)
    return exit_code


if __name__ == "__main__":
    sys.exit(run_cmt_pipeline_scraper())