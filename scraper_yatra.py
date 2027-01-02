import os
import random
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
    reset_profile_directory,
    save_fare_rows,
    save_null_slot,
    setup_scraper_logging,
    should_yield,
    wait_until_condition,
    write_pipeline_status,
)

SOURCE_NAME = "Yatra"
CONSECUTIVE_BLOCK_LIMIT = 2
COOLDOWN_SECONDS = 20 * 60

CARD_SELECTOR = 'article[data-flight-id], article.card-lift, .flightItem, div[class*="flightItem"]'
CARRIER_FLIGHT_RE = re.compile(rf"\b({KNOWN_CARRIER_PREFIXES_REGEX})[-\s]?(\d{{2,4}})\b", re.IGNORECASE)

BLOCK_PHRASES = (
    "404 not found",
    "uhmm.. can't find",
    "access denied",
    "reference #",
)

NO_FLIGHTS_PHRASES = (
    "no flights found",
    "sorry, there are no flights",
    "no flights available",
    "we couldn't find any flights",
    "no matching flights",
)


class YatraBlockException(Exception):
    """Raised when Yatra returns a 404 soft-block or Akamai challenge."""
    pass


def is_yatra_block_text(body_text: str) -> bool:
    lower = (body_text or "").lower()
    return any(p in lower for p in BLOCK_PHRASES)


def is_yatra_no_flights_text(body_text: str) -> bool:
    if is_yatra_block_text(body_text):
        return False
    lower = (body_text or "").lower()
    return any(p in lower for p in NO_FLIGHTS_PHRASES)


def launch_yatra_session(p, user_data_dir: str):
    """Launches real Chrome with stealth and dynamically warms up www.yatra.com for a valid _abck cookie."""
    is_headless = os.environ.get("HEADLESS_MODE") == "1"
    context = p.chromium.launch_persistent_context(
        user_data_dir=user_data_dir,
        channel="chrome",
        headless=is_headless,
        viewport={"width": 1920, "height": 1080},
        args=[
            "--disable-blink-features=AutomationControlled",
            "--start-maximized",
            "--test-type",
        ],
        ignore_default_args=["--enable-automation"],
    )
    page = context.pages[0] if context.pages else context.new_page()

    print("Initializing Yatra gateway session & generating Akamai sensor cookie...", flush=True)
    try:
        page.goto("https://www.yatra.com", wait_until="domcontentloaded", timeout=45000)
        wait_until_condition(
            page,
            lambda: bool(
                page.evaluate(
                    "() => document.readyState !== 'loading' && document.cookie.length > 0 && (document.body ? document.body.innerText.length > 100 : false)"
                )
            ),
            timeout_ms=8000,
            poll_ms=250,
        )
        human_settle(page, 350, 650)
        page.mouse.move(random.randint(300, 900), random.randint(200, 600))
        page.evaluate("window.scrollBy(0, 300);")
        human_settle(page, 450, 800)
    except Exception as e:
        print(f"⚠️ Gateway warmup warning: {e}", flush=True)

    return context, page


def parse_yatra_records(raw_records: list[dict], origin: str, dest: str, route: str, window: int) -> list[tuple]:
    """
    Normalizes Yatra extracted card objects in Python:
    - Enforces safe INR fare bounds and bidirectional alternate-airport check
    - Preserves multi-leg flight numbers ('6E-101/6E-202') and rejects 'UNKNOWN'
    - Replaces 'Yatra Partner' / blank airline fallbacks via carrier-prefix mapping
    """
    origin_u, dest_u = origin.upper(), dest.upper()
    unique: dict[tuple[str, str], tuple] = {}

    for rec in raw_records or []:
        text = rec.get("raw_text") or ""
        if has_alternate_airport(text, origin_u, dest_u):
            continue

        flight_no = (rec.get("flight_no") or "").strip().upper()
        if not flight_no or flight_no == "UNKNOWN":
            fn_matches = CARRIER_FLIGHT_RE.findall(text)
            if not fn_matches:
                continue
            norm_nums = []
            for prefix, num in fn_matches:
                fn = f"{prefix.upper()}-{num}"
                if fn not in norm_nums:
                    norm_nums.append(fn)
            flight_no = "/".join(norm_nums)

        try:
            fare = float(rec.get("fare") or 0)
        except (TypeError, ValueError):
            fare = 0.0
        if not (1500 < fare < 75000):
            prices = parse_inr_prices(text, min_fare=1500.0, max_fare=75000.0)
            if not prices:
                continue
            fare = min(prices)

        dep_time = (rec.get("departure_time") or "").strip()
        if not re.match(r"^\d{2}:\d{2}$", dep_time):
            t_matches = re.findall(r"\b(\d{2}:\d{2})\b", text)
            dep_time = t_matches[0] if t_matches else "00:00"

        airline = (rec.get("airline") or "").strip()
        if not airline or any(bad in airline.lower() for bad in ("yatra partner", "partner", "unknown")):
            airline = infer_airline_from_flight_no(flight_no, fallback="")
            if not airline:
                continue

        key = (flight_no, dep_time)
        row = (
            airline,
            route,
            window,
            round(fare * 0.85, 2),
            round(fare * 0.15, 2),
            fare,
            SOURCE_NAME,
            dep_time,
            flight_no,
        )
        if key not in unique or fare < unique[key][5]:
            unique[key] = row

    return list(unique.values())


def run_yatra_scraper() -> int:
    install_winerror6_hooks()
    setup_scraper_logging()

    if not has_any_pending_slots(SOURCE_NAME, TOP_20_ROUTES, ADVANCE_WINDOWS, require_non_null=True):
        print(f"⏩ {SOURCE_NAME}: All 100/100 slots already collected today. Skipping browser launch.", flush=True)
        write_pipeline_status("DONE", reason="All slots already collected today", slots_scraped=0)
        return EXIT_OK

    print("Launching Yatra Multi-Route Scraper (Dynamic Waits + Akamai Defense + Cooperative Yield)...", flush=True)
    user_data_dir = os.path.join(os.getcwd(), "yatra_browser_profile")
    managed = is_orchestrator_managed()

    routes_processed = 0
    slots_scraped_this_run = 0
    consecutive_blocks = 0
    exit_code = EXIT_OK
    abort_run = False

    with Stealth().use_sync(sync_playwright()) as p:
        context, page = launch_yatra_session(p, user_data_dir)

        try:
            for route_idx, route in enumerate(TOP_20_ROUTES):
                if abort_run:
                    break
                origin, dest = route.split("-")
                is_last_route = (route_idx == len(TOP_20_ROUTES) - 1)

                if all(is_already_scraped(route, w, SOURCE_NAME, require_non_null=True) for w in ADVANCE_WINDOWS):
                    print(f"\n⏩ Route {route} completely skipped (already collected today). Moving immediately to next.", flush=True)
                    continue

                scraped_any_window = False

                for win_idx, window in enumerate(ADVANCE_WINDOWS):
                    if abort_run:
                        break
                    is_last_window = (win_idx == len(ADVANCE_WINDOWS) - 1)
                    is_last_slot = is_last_route and is_last_window

                    if should_yield():
                        print("🤝 [Yatra] Cooperative yield requested by orchestrator. Closing cleanly...", flush=True)
                        write_pipeline_status(
                            "YIELDED",
                            reason="Cooperative yield requested by orchestrator",
                            slots_scraped=slots_scraped_this_run,
                        )
                        exit_code = EXIT_YIELDED
                        abort_run = True
                        break

                    if is_already_scraped(route, window, SOURCE_NAME, require_non_null=True):
                        print(f"⏩ Yatra: {route} | T+{window} already collected today. Skipping.", flush=True)
                        continue

                    scraped_any_window = True
                    future_date_obj = datetime.now(IST) + timedelta(days=window)
                    date_str = future_date_obj.strftime("%d/%m/%Y")
                    print(f"\n--- Yatra Scraping: {route} | T+{window} Days ({date_str}) ---", flush=True)

                    success = False
                    for attempt in range(1, 3):
                        try:
                            url = (
                                f"https://flight.yatra.com/air-search-ui/dom2/trigger?"
                                f"type=O&viewName=normal&flexi=0&noOfSegments=1&origin={origin}&originCountry=IN"
                                f"&destination={dest}&destinationCountry=IN&flight_depart_date={date_str}"
                                f"&ADT=1&CHD=0&INF=0&class=Economy&source=fresco-home"
                            )
                            page.goto(url, wait_until="domcontentloaded", timeout=50000)

                            # Dynamic results wait: checks flight cards/prices FIRST so words like "waiting"
                            # on a rendered flight page never trigger a false 40s WAF timeout.
                            load_state = {"val": "TIMEOUT"}

                            def _check_yatra_ready():
                                try:
                                    body_text = page.evaluate("() => document.body ? document.body.innerText : ''")
                                except Exception:
                                    return False

                                if is_yatra_block_text(body_text):
                                    load_state["val"] = "BLOCKED"
                                    return True

                                card_cnt = page.locator(CARD_SELECTOR).count()
                                if card_cnt > 0 and (body_text.count("₹") > 2 or body_text.count("Rs") > 2):
                                    load_state["val"] = "CARDS"
                                    return True

                                if is_yatra_no_flights_text(body_text):
                                    load_state["val"] = "EMPTY"
                                    return True

                                if body_text.count("₹") > 4 or body_text.count("Rs") > 4:
                                    load_state["val"] = "CARDS"
                                    return True

                                return False

                            wait_until_condition(page, _check_yatra_ready, timeout_ms=40000, poll_ms=350)

                            if load_state["val"] == "BLOCKED":
                                raise YatraBlockException("Yatra 404 / WAF soft-block triggered.")
                            if load_state["val"] == "TIMEOUT":
                                raise YatraBlockException("Flights not rendered (timeout or Akamai hold).")
                            if load_state["val"] == "EMPTY":
                                print(f"ℹ️ Yatra returned no flights for {route} T+{window}. Logging NULL.", flush=True)
                                save_null_slot("Yatra", route, window, SOURCE_NAME)
                                consecutive_blocks = 0
                                slots_scraped_this_run += 1
                                success = True
                                break

                            print("Page loaded. Executing dynamic adaptive scroll loop...", flush=True)
                            expected_total = page.evaluate("""() => {
                                let m = (document.body ? document.body.innerText : '').match(/(\\d+)\\s+flights?/i);
                                return m ? parseInt(m[1], 10) : 0;
                            }""")
                            if expected_total > 0:
                                print(f"Target flight count from page header: {expected_total}", flush=True)

                            prev_card_count = page.locator(CARD_SELECTOR).count()
                            no_new_streak = 0
                            for step in range(1, 60):
                                if expected_total > 0 and prev_card_count >= expected_total:
                                    print(f"All {expected_total} flights fully rendered (step {step}).", flush=True)
                                    break

                                page.evaluate("window.scrollBy(0, 1200);")
                                grew = wait_until_condition(
                                    page,
                                    lambda pc=prev_card_count: page.locator(CARD_SELECTOR).count() > pc,
                                    timeout_ms=650,
                                    poll_ms=160,
                                )
                                card_count = page.locator(CARD_SELECTOR).count()
                                if expected_total > 0 and card_count >= expected_total:
                                    print(f"All {expected_total} flights fully rendered (step {step}).", flush=True)
                                    break

                                if grew or card_count > prev_card_count:
                                    no_new_streak = 0
                                    prev_card_count = card_count
                                else:
                                    no_new_streak += 1
                                    if no_new_streak >= 2:
                                        page.evaluate("window.scrollTo(0, document.body.scrollHeight);")
                                        human_settle(page, 450, 700)
                                        card_count = page.locator(CARD_SELECTOR).count()
                                        if card_count > prev_card_count:
                                            prev_card_count = card_count
                                            no_new_streak = 0
                                        elif no_new_streak >= 3:
                                            print(f"Reached bottom of search results with {card_count} cards.", flush=True)
                                            break

                            page.evaluate("window.scrollTo(0, document.body.scrollHeight);")
                            human_settle(page, 350, 550)

                            raw_records = page.evaluate(f"""() => {{
                                let records = [];
                                let cards = document.querySelectorAll('{CARD_SELECTOR}');

                                cards.forEach(card => {{
                                    if (card.classList && card.classList.contains('srp-offer-card')) {{
                                        return;
                                    }}
                                    let text = card.innerText || "";

                                    let cardOrig = "";
                                    let cardDest = "";

                                    let codes = Array.from(text.matchAll(/\\(([A-Z]{{3}})\\)/g)).map(m => m[1]);
                                    if (codes.length >= 2) {{
                                        cardOrig = codes[0];
                                        cardDest = codes[codes.length - 1];
                                    }}

                                    if (!cardOrig || !cardDest) {{
                                        let origNode = card.querySelector('.mob-origin');
                                        let destNode = card.querySelector('.arrival-details .mob-origin');
                                        if (origNode && destNode) {{
                                            let origMatch = (origNode.innerText || '').match(/\\(([A-Z]{{3}})\\)/);
                                            let destMatch = (destNode.innerText || '').match(/\\(([A-Z]{{3}})\\)/);
                                            if (origMatch) cardOrig = origMatch[1];
                                            if (destMatch) cardDest = destMatch[1];
                                        }}
                                    }}

                                    let flightId = card.getAttribute('data-flight-id') || "";
                                    if ((!cardOrig || !cardDest) && flightId.length >= 6 && /^[A-Z]{{6}}/.test(flightId)) {{
                                        cardOrig = flightId.slice(0, 3);
                                        let matchDest = flightId.match(/([A-Z]{{3}})[A-Z0-9]{{2}}\\d{{3,4}}[A-Z0-9]*_\\w+$/);
                                        cardDest = matchDest ? matchDest[1] : flightId.slice(3, 6);
                                    }}

                                    if (cardOrig !== '{origin}' || cardDest !== '{dest}') {{
                                        return;
                                    }}

                                    let airline = "";
                                    let logoImg = card.querySelector('img[alt*="logo" i]');
                                    if (logoImg && logoImg.getAttribute('alt')) {{
                                        airline = logoImg.getAttribute('alt').replace(/\\s*logo/i, '').trim();
                                    }}
                                    if (!airline) {{
                                        let airlineEl = card.querySelector('span[role="heading"]');
                                        if (airlineEl) {{
                                            airline = airlineEl.getAttribute('title') || airlineEl.innerText.trim();
                                        }}
                                    }}
                                    if (!airline) {{
                                        let pAir = card.querySelector('p[class*="font-semibold"]');
                                        if (pAir) {{
                                            airline = pAir.innerText.trim();
                                        }}
                                    }}

                                    let flightNo = "";
                                    if (flightId) {{
                                        let segMatches = Array.from(flightId.matchAll(/[A-Z]{{6}}([A-Z0-9]{{2}}\\d{{3,4}})/g)).map(m => m[1]);
                                        if (segMatches.length > 0) {{
                                            let flNums = segMatches.map(m => m.slice(0, 2) + '-' + m.slice(2));
                                            flightNo = Array.from(new Set(flNums)).join('/');
                                        }} else {{
                                            let mId = flightId.match(/^[A-Z]{{6}}([A-Z0-9]{{2}})(\\d{{3,4}})/);
                                            if (mId) flightNo = mId[1] + '-' + mId[2];
                                        }}
                                    }}
                                    if (!flightNo) {{
                                        let flNoEl = card.querySelector('.fl-no span, .font-lightgrey.fl-no');
                                        if (flNoEl && flNoEl.innerText.trim()) {{
                                            flightNo = flNoEl.innerText.trim();
                                        }}
                                    }}
                                    if (flightNo) {{
                                        flightNo = flightNo.replace(/\\s+/g, '-');
                                        if (!flightNo.includes('-') && flightNo.length >= 3) {{
                                            flightNo = flightNo.slice(0, 2) + '-' + flightNo.slice(2);
                                        }}
                                    }}

                                    let timeEl = card.querySelector('.mob-time, p[class*="tabular-nums"][class*="font-bold"]');
                                    let depTime = timeEl ? timeEl.innerText.trim() : "";
                                    if (!depTime || !/^\\d{{2}}:\\d{{2}}$/.test(depTime)) {{
                                        let tMatch = text.match(/\\b(\\d{{2}}:\\d{{2}})\\b/);
                                        depTime = tMatch ? tMatch[0] : "";
                                    }}

                                    let cleanPrice = 0;
                                    let priceEl = card.querySelector('.ow-price-above-btn, .price, p[class*="font-extrabold"], p[class*="text-xl"]');
                                    if (priceEl && priceEl.innerText) {{
                                        let m = priceEl.innerText.match(/([\\d,]+)/);
                                        if (m) {{
                                            let val = parseInt(m[1].replace(/,/g, ''), 10);
                                            if (!isNaN(val) && val > 1500 && val < 75000) cleanPrice = val;
                                        }}
                                    }}
                                    if (!cleanPrice) {{
                                        let pMatches = Array.from(text.matchAll(/(?:₹|Rs\\.?|INR)\\s*([\\d,]+)/gi))
                                            .map(m => parseInt(m[1].replace(/,/g, ''), 10))
                                            .filter(v => !isNaN(v) && v > 1500 && v < 75000);
                                        if (pMatches.length > 0) {{
                                            cleanPrice = Math.min(...pMatches);
                                        }}
                                    }}

                                    if (cleanPrice > 1500) {{
                                        records.push({{
                                            airline: airline,
                                            flight_no: flightNo,
                                            departure_time: depTime,
                                            fare: cleanPrice,
                                            raw_text: text
                                        }});
                                    }}
                                }});
                                return records;
                            }}""")

                            valid_rows = parse_yatra_records(raw_records, origin, dest, route, window)

                            if valid_rows:
                                save_fare_rows(valid_rows)
                                print(f"✅ Saved {len(valid_rows)} verified records (Attempt {attempt}).", flush=True)
                                consecutive_blocks = 0
                                slots_scraped_this_run += 1
                                success = True
                                break
                            else:
                                raise Exception("Zero valid flights matched route criteria.")

                        except YatraBlockException as e:
                            print(f"🛡️ Yatra Block/404 detected (Attempt {attempt}): {e}", flush=True)
                            try:
                                context.close()
                            except Exception:
                                pass
                            time.sleep(2.5)
                            reset_profile_directory(user_data_dir, label="Yatra")
                            if attempt == 1:
                                cooldown = random.uniform(25, 40) if managed else random.uniform(45, 65)
                                print(f"⏳ Cooling down {round(cooldown, 1)}s before fresh session retry...", flush=True)
                                time.sleep(cooldown)
                                context, page = launch_yatra_session(p, user_data_dir)
                            else:
                                consecutive_blocks += 1
                                if not (managed and consecutive_blocks >= CONSECUTIVE_BLOCK_LIMIT) and not is_last_slot:
                                    context, page = launch_yatra_session(p, user_data_dir)

                        except Exception as e:
                            print(f"⚠️ Yatra Attempt {attempt} failed: {e}", flush=True)
                            if attempt == 1:
                                time.sleep(6)

                    if not success and consecutive_blocks >= CONSECUTIVE_BLOCK_LIMIT and managed:
                        reason = f"Yatra Akamai/404 block persisted ({consecutive_blocks} slots)"
                        print(
                            f"🛑 [Yatra] {reason}. Yielding browser slot for {COOLDOWN_SECONDS // 60}m cooldown...",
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

                    if not abort_run and not is_last_window:
                        win_jitter = random.uniform(6.0, 11.0)
                        print(f"⏳ Pacing {round(win_jitter, 1)}s before next window...", flush=True)
                        time.sleep(win_jitter)

                if scraped_any_window and not abort_run:
                    routes_processed += 1
                    if not is_last_route:
                        if routes_processed % 3 == 0:
                            print("\n🔄 Batch limit reached (3 routes). Rotating Yatra profile & resting...", flush=True)
                            try:
                                context.close()
                            except Exception:
                                pass
                            time.sleep(2.5)
                            reset_profile_directory(user_data_dir, label="Yatra")
                            time.sleep(random.uniform(12.0, 20.0))
                            context, page = launch_yatra_session(p, user_data_dir)
                        else:
                            route_jitter = random.uniform(12.0, 18.0)
                            print(f"\n⏳ Route complete. Resting {round(route_jitter, 1)}s before next route...", flush=True)
                            time.sleep(route_jitter)

        finally:
            try:
                context.close()
            except Exception:
                pass

    if exit_code == EXIT_OK:
        write_pipeline_status("DONE", reason="Pass complete", slots_scraped=slots_scraped_this_run)
        print("\n🎉 Yatra Multi-Route Scraping Complete!", flush=True)
    return exit_code


if __name__ == "__main__":
    sys.exit(run_yatra_scraper())
