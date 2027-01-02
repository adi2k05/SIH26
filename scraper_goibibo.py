import os
import re
import sys
import time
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

SOURCE_NAME = "Goibibo"
CONSECUTIVE_BLOCK_THRESHOLD = 2
COOLDOWN_SECONDS = 15 * 60

CARD_SELECTOR = 'div[class*="flightCard"], div.ListingCardWrap, div.sbox-flight-item'
CARRIER_FLIGHT_RE = re.compile(rf"\b({KNOWN_CARRIER_PREFIXES_REGEX})[-\s]?(\d{{2,4}})\b", re.IGNORECASE)

STRICT_NO_FLIGHTS_PHRASES = (
    "no flights found",
    "no flights available",
    "no results found",
    "we couldn't find any flights",
    "no flights on this route",
)

BLOCK_PHRASES = (
    "network problem",
    "unable to connect",
    "access denied",
)


def is_block_text(body_text: str) -> bool:
    lower = (body_text or "").lower()
    return any(p in lower for p in BLOCK_PHRASES)


def is_no_flights_text(body_text: str, allow_sold_out: bool = False) -> bool:
    if is_block_text(body_text):
        return False
    lower = (body_text or "").lower()
    if any(p in lower for p in STRICT_NO_FLIGHTS_PHRASES):
        return True
    if allow_sold_out and "sold out" in lower:
        return True
    return False


def launch_goibibo_browser(p, user_data_dir: str):
    """Launches a persistent Chrome context for Goibibo."""
    is_headless = os.environ.get("HEADLESS_MODE") == "1"
    return p.chromium.launch_persistent_context(
        user_data_dir=user_data_dir,
        channel="chrome",
        headless=is_headless,
        viewport={"width": 1920, "height": 1080},
        args=["--disable-blink-features=AutomationControlled", "--start-maximized"],
        ignore_default_args=["--enable-automation"],
    )


def warmup_session(active_page) -> None:
    print("🌐 Initializing session on Goibibo homepage...", flush=True)
    try:
        active_page.goto("https://www.goibibo.com/", wait_until="domcontentloaded", timeout=60000)
        wait_until_condition(
            active_page,
            lambda: bool(
                active_page.evaluate(
                    "() => document.readyState !== 'loading' && (document.body ? document.body.innerText.length > 120 : false)"
                )
            ),
            timeout_ms=8000,
            poll_ms=250,
        )
        human_settle(active_page, 400, 750)
        active_page.evaluate("""() => {
            let closeBtn = document.querySelector('span[class*="close"], button[class*="close"], [aria-label="Close"]');
            if (closeBtn) closeBtn.click();
        }""")
        human_settle(active_page, 200, 350)
    except Exception:
        pass


def dismiss_goibibo_overlays(page) -> None:
    try:
        page.evaluate("""() => {
            let closeBtn = document.querySelector(
                'span[class*="close"], button[class*="close"], [aria-label="Close"], img[alt*="close"], div[class*="modal"] span'
            );
            if (closeBtn) closeBtn.click();

            let overlays = document.querySelectorAll('div[class*="modal"], div[class*="overlay"], div[role="dialog"]');
            overlays.forEach(el => {
                let txt = el.innerText || "";
                if (txt.includes("Login") || txt.includes("Signup") || txt.includes("Mobile Number")) {
                    el.remove();
                }
            });
            document.body.style.overflow = 'auto';
        }""")
    except Exception:
        pass


def parse_goibibo_cards(raw_cards: list[str], origin: str, dest: str) -> list[dict]:
    """
    Normalizes Goibibo card texts in Python with bidirectional alternate-airport blocking,
    safe INR price parsing, multi-leg flight-number preservation, and canonical airline recovery.
    """
    origin_u, dest_u = origin.upper(), dest.upper()
    unique: dict[tuple[str, str], dict] = {}

    for text in raw_cards or []:
        if not text or len(text) < 25:
            continue
        if has_alternate_airport(text, origin_u, dest_u):
            continue

        fn_matches = CARRIER_FLIGHT_RE.findall(text)
        if not fn_matches:
            continue

        norm_nums = []
        for prefix, num in fn_matches:
            fn = f"{prefix.upper()}-{num}"
            if fn not in norm_nums:
                norm_nums.append(fn)
        flight_no = "/".join(norm_nums)

        lines = [l.strip() for l in text.split("\n") if l.strip()]
        airline = ""
        for i, line in enumerate(lines[:10]):
            if CARRIER_FLIGHT_RE.search(line):
                if i > 0:
                    airline = lines[i - 1]
                break

        if not airline or any(bad in airline.lower() for bad in ("unknown", "partner", "view fares", "goibibo")):
            airline = infer_airline_from_flight_no(flight_no, fallback="Goibibo")

        times = re.findall(r"\b(\d{2}:\d{2})\b", text)
        dep_time = times[0] if times else ""

        clean_prices = parse_inr_prices(text, min_fare=1500.0, max_fare=75000.0)
        if not clean_prices:
            continue
        min_fare = min(clean_prices)

        key = (flight_no, dep_time)
        if key not in unique or min_fare < unique[key]["total_fare"]:
            unique[key] = {
                "airline": airline,
                "flight_no": flight_no,
                "departure_time": dep_time,
                "base_fare": round(min_fare * 0.85, 2),
                "taxes_fees": round(min_fare * 0.15, 2),
                "total_fare": min_fare,
                "ota_source": SOURCE_NAME,
            }

    return list(unique.values())


def wait_for_goibibo_results(page, timeout_ms: int = 18000) -> str:
    """Dynamically waits until flight cards, WAF block, or no-flights state renders."""
    state = {"val": "TIMEOUT"}

    def _check():
        if page.locator(CARD_SELECTOR).count() > 0:
            state["val"] = "CARDS"
            return True
        txt = page.evaluate("() => document.body ? document.body.innerText : ''")
        if is_block_text(txt):
            state["val"] = "BLOCKED"
            return True
        if is_no_flights_text(txt, allow_sold_out=False):
            state["val"] = "NO_FLIGHTS"
            return True
        return False

    wait_until_condition(page, _check, timeout_ms=timeout_ms, poll_ms=350)
    return state["val"]


def run_goibibo_scraper() -> int:
    install_winerror6_hooks()
    setup_scraper_logging()

    if not has_any_pending_slots(SOURCE_NAME, TOP_20_ROUTES, ADVANCE_WINDOWS):
        print(f"⏩ {SOURCE_NAME}: All 100/100 slots already collected today. Skipping browser launch.", flush=True)
        write_pipeline_status("DONE", reason="All slots already collected today", slots_scraped=0)
        return EXIT_OK

    print("Launching Goibibo Aggregator Scraper (Dynamic Waits + Strict Hygiene + Cooperative Yield)...", flush=True)

    user_data_dir = os.path.join(os.getcwd(), "goibibo_browser_profile")
    slots_scraped_this_run = 0
    consecutive_blocks = 0
    exit_code = EXIT_OK
    abort_run = False

    with sync_playwright() as p:
        context = launch_goibibo_browser(p, user_data_dir)
        page = context.pages[0] if context.pages else context.new_page()

        try:
            warmup_session(page)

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
                        print("🤝 [Goibibo] Cooperative yield requested by orchestrator. Closing cleanly...", flush=True)
                        write_pipeline_status(
                            "YIELDED",
                            reason="Cooperative yield requested by orchestrator",
                            slots_scraped=slots_scraped_this_run,
                        )
                        exit_code = EXIT_YIELDED
                        abort_run = True
                        break

                    if is_already_scraped(route, window, SOURCE_NAME):
                        print(f"⏩ Goibibo: {route} | T+{window} already collected today. Skipping.", flush=True)
                        continue

                    future_date_obj = datetime.now(IST) + timedelta(days=window)
                    date_str = future_date_obj.strftime("%d/%m/%Y")

                    url = (
                        f"https://www.goibibo.com/flight/search?"
                        f"itinerary={origin}-{dest}-{date_str}&tripType=O&paxType=A-1_C-0_I-0&intl=false&cabinClass=E&lang=eng"
                    )
                    print(f"\n--- Goibibo Scraping: {route} | T+{window} Days ({date_str}) ---", flush=True)

                    success = False

                    for attempt in range(1, 3):
                        try:
                            page.goto(url, wait_until="domcontentloaded", timeout=60000)
                            load_state = wait_for_goibibo_results(page, timeout_ms=18000)

                            if load_state == "NO_FLIGHTS":
                                for rapid_retry in range(3):
                                    print(
                                        f"⚠️ 'No Flights' detected on load. Rapid refreshing to confirm ({rapid_retry + 1}/3)...",
                                        flush=True,
                                    )
                                    page.reload(wait_until="domcontentloaded", timeout=45000)
                                    load_state = wait_for_goibibo_results(page, timeout_ms=12000)
                                    if load_state != "NO_FLIGHTS":
                                        break

                            if load_state == "BLOCKED":
                                raise Exception("Network block detected on direct URL.")

                            dismiss_goibibo_overlays(page)
                            human_settle(page, 200, 400)

                            print("📜 Scrolling and extracting virtualized flights...", flush=True)

                            collected_raw_cards: set[str] = set()
                            flight_records: list[dict] = []

                            for extract_retry in range(2):
                                last_height = page.evaluate("document.body.scrollHeight")
                                stagnant_scrolls = 0

                                for _ in range(30):
                                    page.evaluate("""() => {
                                        let btns = Array.from(document.querySelectorAll('button, span, div'));
                                        let okayBtn = btns.find(
                                            b => b.innerText && (b.innerText.includes('OKAY, GOT IT!') || b.innerText.includes('GOT IT'))
                                        );
                                        if (okayBtn) okayBtn.click();

                                        let closeIcon = document.querySelector('[class*="crossIcon"], [class*="icon-close"], span.close');
                                        if (closeIcon) closeIcon.click();
                                    }""")

                                    batch_texts = page.evaluate(f"""() => {{
                                        let cards = document.querySelectorAll('{CARD_SELECTOR}');
                                        return Array.from(cards).map(c => c.innerText || "").filter(t => t.length >= 25);
                                    }}""")
                                    prev_seen = len(collected_raw_cards)
                                    collected_raw_cards.update(batch_texts)

                                    page.evaluate("window.scrollBy(0, 950);")
                                    grew = wait_until_condition(
                                        page,
                                        lambda lh=last_height: page.evaluate("document.body.scrollHeight") > lh,
                                        timeout_ms=950,
                                        poll_ms=180,
                                    )
                                    new_height = page.evaluate("document.body.scrollHeight")
                                    if grew or new_height > last_height or len(collected_raw_cards) > prev_seen:
                                        last_height = new_height
                                        stagnant_scrolls = 0
                                    else:
                                        stagnant_scrolls += 1
                                        if stagnant_scrolls >= 3:
                                            break

                                flight_records = parse_goibibo_cards(list(collected_raw_cards), origin, dest)
                                if flight_records:
                                    break

                                body_text_post = page.locator("body").inner_text()
                                if is_no_flights_text(body_text_post, allow_sold_out=True):
                                    break
                                if extract_retry == 0:
                                    print("🖱️ Flights not extracted despite page load. Simulating native click and retrying...", flush=True)
                                    page.mouse.click(10, 10)
                                    human_settle(page, 800, 1200)

                            if flight_records:
                                rows = [
                                    (
                                        rec["airline"],
                                        route,
                                        window,
                                        rec["base_fare"],
                                        rec["taxes_fees"],
                                        rec["total_fare"],
                                        rec["ota_source"],
                                        rec["departure_time"],
                                        rec["flight_no"],
                                    )
                                    for rec in flight_records
                                ]
                                save_fare_rows(rows)
                                print(f"✅ Saved {len(flight_records)} records to DB for T+{window}.", flush=True)
                                consecutive_blocks = 0
                                slots_scraped_this_run += 1
                                success = True
                                break
                            else:
                                body_text = page.locator("body").inner_text()
                                if is_no_flights_text(body_text, allow_sold_out=True):
                                    save_null_slot("Goibibo Aggregator", route, window, SOURCE_NAME)
                                    print(f"ℹ️ Goibibo returned no flights for T+{window}. Logging NULL.", flush=True)
                                    consecutive_blocks = 0
                                    slots_scraped_this_run += 1
                                    success = True
                                    break
                                raise Exception("No valid flights extracted despite page load.")

                        except Exception as e:
                            print(f"⚠️ Goibibo Attempt {attempt} failed: {e}", flush=True)
                            if attempt == 1:
                                print("🛡️ WAF/HTTP2 block detected! Engaging defense protocols (Clearing Profile)...", flush=True)
                                try:
                                    context.close()
                                except Exception:
                                    pass
                                time.sleep(2.5)
                                reset_profile_directory(user_data_dir, label="Goibibo")
                                time.sleep(3.5)
                                print("🔄 Spinning up a fresh browser for retry...", flush=True)
                                context = launch_goibibo_browser(p, user_data_dir)
                                page = context.pages[0] if context.pages else context.new_page()
                                warmup_session(page)
                            else:
                                consecutive_blocks += 1

                    if not success and consecutive_blocks >= CONSECUTIVE_BLOCK_THRESHOLD and is_orchestrator_managed():
                        reason = f"{consecutive_blocks} consecutive blocked slots after profile reset"
                        print(
                            f"🛑 [Goibibo] {reason}. Yielding browser slot for {COOLDOWN_SECONDS // 60}m cooldown...",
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

                    if success and not abort_run and not is_last_slot:
                        time.sleep(2.5)
        finally:
            try:
                context.close()
            except Exception:
                pass

    if exit_code == EXIT_OK:
        write_pipeline_status("DONE", reason="Pass complete", slots_scraped=slots_scraped_this_run)
        print("\n🎉 Goibibo Pipeline Scraping Complete!", flush=True)
    return exit_code


if __name__ == "__main__":
    sys.exit(run_goibibo_scraper())
