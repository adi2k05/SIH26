import os
import random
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
    SELECT_ALL_KEY,
    TOP_20_ROUTES,
    has_alternate_airport,
    has_any_pending_slots,
    human_settle,
    install_winerror6_hooks,
    is_already_scraped,
    is_orchestrator_managed,
    parse_inr_prices,
    reset_profile_directory,
    save_fare_rows,
    save_null_slot,
    setup_scraper_logging,
    should_yield,
    wait_for_any_selector,
    wait_until_condition,
    write_pipeline_status,
)

SOURCE_NAME = "IndiGo Direct"

# IndiGo reliably serves ~80-85 slots before hitting a ~30m IP/session wall.
# In managed overnight mode, yield proactively after 75 slots for 35m so other
# scrapers use the slot, then finish the remaining 25 slots cleanly.
MANAGED_BURST_SLOTS = int(os.environ.get("INDIGO_BURST_LIMIT", "75"))
BURST_COOLDOWN_SECONDS = int(os.environ.get("INDIGO_BURST_COOLDOWN_SECONDS", str(35 * 60)))
BLOCK_COOLDOWN_SECONDS = int(os.environ.get("INDIGO_BLOCK_COOLDOWN_SECONDS", str(30 * 60)))
CONSECUTIVE_SOFT_BLOCK_LIMIT = 2

CARD_SELECTOR = 'div[class*="fare-accordion"], div[class*="srp__search-result"], div[class*="flight-card"], div[class*="card-item"]'


class SoftBlockException(Exception):
    """Custom exception raised when IndiGo's WAF soft-blocks the session."""
    pass


def launch_indigo_browser(p, user_data_dir: str):
    """Launches a persistent Chrome context for IndiGo."""
    is_headless = os.environ.get("HEADLESS_MODE") == "1"
    return p.chromium.launch_persistent_context(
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


def parse_indigo_cards(raw_cards: list[dict], origin: str, dest: str, window_days: int) -> list[dict]:
    """
    Validates & normalizes IndiGo flight cards in Python:
    - Bidirectional alternate-airport filter (NMI/HDO/GOX/Mopa/Hindon/Navi Mumbai)
    - Safe INR price parser (eliminates [₹|Rs] bug)
    - Multi-leg connecting flight preservation ('6E-101/6E-202')
    """
    origin_u, dest_u = origin.upper(), dest.upper()
    unique: dict[tuple[str, str], dict] = {}

    for item in raw_cards or []:
        card_text = item.get("text") or ""
        if len(card_text) < 20:
            continue
        if has_alternate_airport(card_text, origin_u, dest_u):
            continue

        prices = parse_inr_prices(card_text, min_fare=1500.0, max_fare=75000.0)
        if not prices:
            continue
        total_fare = min(prices)

        fn_source = f"{item.get('fn_text') or ''}\n{card_text}"
        fn_matches = re.findall(r"\b6E[-\s]?(\d{2,4})\b", fn_source, flags=re.IGNORECASE)
        if fn_matches:
            norm_nums = []
            for num in fn_matches:
                fn = f"6E-{num}"
                if fn not in norm_nums:
                    norm_nums.append(fn)
            flight_number = "/".join(norm_nums)
        else:
            flight_number = "6E-IndiGo"

        times = re.findall(r"\b(\d{2}:\d{2})\b", card_text)
        dep_time = times[0] if times else ""

        key = (flight_number, dep_time)
        if key not in unique or total_fare < unique[key]["total_fare"]:
            unique[key] = {
                "airline": "IndiGo",
                "flight_number": flight_number,
                "route": f"{origin_u}-{dest_u}",
                "advance_window_days": window_days,
                "departure_time": dep_time,
                "base_fare": round(total_fare * 0.85, 2),
                "taxes_fees": round(total_fare * 0.15, 2),
                "total_fare": total_fare,
                "ota_source": SOURCE_NAME,
            }

    return list(unique.values())


def scrape_indigo_route(page, origin: str, dest: str, window_days: int):
    target_date = datetime.now(IST) + timedelta(days=window_days)
    target_yyyy_mm_dd = target_date.strftime("%Y-%m-%d")
    display_date = target_date.strftime("%d/%m/%Y")

    print(f"\n--- IndiGo Scraping: {origin} -> {dest} | T+{window_days} Days ({display_date}) ---", flush=True)

    page.goto("https://www.goindigo.in/", wait_until="domcontentloaded", timeout=60000)
    page.locator("div[class*='search-widget-form-body__from']").first.wait_for(state="visible", timeout=20000)
    human_settle(page, 300, 550)

    page.evaluate("""() => {
        let overlays = document.querySelectorAll('.cookie-policy, [class*="cookie"], [class*="overlay"], .loginModal');
        overlays.forEach(el => el.remove());
        document.body.style.overflow = 'auto';
    }""")
    human_settle(page, 180, 320)

    try:
        page.locator("label:has-text('One Way'), input[value='one-way']").first.click(force=True, timeout=1500)
    except Exception:
        pass

    print(f"📍 Selecting Origin: {origin}...", flush=True)
    page.locator("div[class*='search-widget-form-body__from']").first.click(force=True)
    human_settle(page, 180, 320)

    page.keyboard.press(SELECT_ALL_KEY)
    page.keyboard.press("Backspace")
    page.keyboard.type(origin, delay=120)

    origin_item = page.locator(f"div.city-selection__list-item:has-text('{origin}')").first
    origin_item.wait_for(state="visible", timeout=6000)
    human_settle(page, 150, 280)
    origin_item.click(force=True)
    human_settle(page, 250, 450)

    print(f"📍 Selecting Destination: {dest}...", flush=True)
    page.locator("div[class*='search-widget-form-body__to']").first.click(force=True)
    human_settle(page, 180, 320)

    page.keyboard.press(SELECT_ALL_KEY)
    page.keyboard.press("Backspace")
    page.keyboard.type(dest, delay=120)

    dest_item = page.locator(f"div.city-selection__list-item:has-text('{dest}')").first
    dest_item.wait_for(state="visible", timeout=6000)
    human_settle(page, 150, 280)
    dest_item.click(force=True)
    human_settle(page, 250, 450)

    print(f"📅 Selecting Date: {display_date} (target code: {target_yyyy_mm_dd})...", flush=True)
    page.locator("div[class*='search-widget-form-body__departure']").first.click(force=True)
    page.locator("div[data-date]").first.wait_for(state="visible", timeout=6000)
    human_settle(page, 180, 320)

    date_clicked = False
    for _ in range(6):
        target_cell = page.locator(f"div[data-date='{target_yyyy_mm_dd}']")
        if target_cell.count() > 0 and target_cell.first.is_visible():
            target_cell.first.click(force=True)
            date_clicked = True
            break

        prev_first_date = page.locator("div[data-date]").first.get_attribute("data-date")
        next_btn_icon = page.locator("button.rdrNextButton:nth-of-type(2) i, button[aria-label='Next Month'] i").first
        if next_btn_icon.is_visible():
            next_btn_icon.click(force=True)
        else:
            clicked_js = page.evaluate("""() => {
                let btn = document.querySelector('button.rdrNextButton:nth-of-type(2) i')
                    || document.querySelector('button[aria-label="Next Month"] i');
                if (btn) { btn.click(); return true; }
                return false;
            }""")
            if not clicked_js:
                break

        wait_until_condition(
            page,
            lambda prev=prev_first_date: (
                page.locator(f"div[data-date='{target_yyyy_mm_dd}']").count() > 0
                or page.locator("div[data-date]").first.get_attribute("data-date") != prev
            ),
            timeout_ms=2500,
            poll_ms=150,
        )
        human_settle(page, 150, 280)

    if not date_clicked:
        raise RuntimeError(f"Could not locate calendar day {target_yyyy_mm_dd} in picker.")
    human_settle(page, 250, 450)

    print("🚀 Submitting Search...", flush=True)
    page.locator("button.skyplus-button--filled-primary").first.click(force=True)

    print("⏳ Waiting for flight selection page...", flush=True)
    matched = wait_for_any_selector(
        page,
        [
            "div[class*='fare-accordion']",
            "div[class*='srp__search-result']",
            "div[class*='flight-card']",
            "img[alt='no flight found']",
        ],
        timeout_ms=45000,
        poll_ms=350,
        require_visible=False,
    )

    if not matched:
        try:
            page_text = page.locator("body").inner_text().lower()
        except Exception:
            page_text = ""
        if "we are unable to find flights" in page_text:
            print(f"ℹ️ IndiGo officially returned no flights for T+{window_days}. Logging NULL.", flush=True)
            return "EMPTY"
        raise SoftBlockException("Timed out waiting for IndiGo results (hang or undetected WAF block).")

    if page.locator("img[alt='no flight found']").count() > 0 and page.locator("img[alt='no flight found']").first.is_visible():
        raise SoftBlockException("IndiGo WAF Soft Block (Airplane X icon) detected.")

    wait_until_condition(
        page,
        lambda: any(tok in (page.evaluate("() => document.body ? document.body.innerText : ''") or "") for tok in ("₹", "Rs")),
        timeout_ms=3500,
        poll_ms=200,
    )
    human_settle(page, 250, 450)

    print("📜 Dynamically scrolling to load all rendered flight cards...", flush=True)
    last_height = page.evaluate("document.body.scrollHeight")
    last_cards = page.locator(CARD_SELECTOR).count()
    stagnant = 0
    for _ in range(28):
        page.evaluate("window.scrollBy(0, 1000);")
        grew = wait_until_condition(
            page,
            lambda lh=last_height, lc=last_cards: (
                page.evaluate("document.body.scrollHeight") > lh
                or page.locator(CARD_SELECTOR).count() > lc
            ),
            timeout_ms=900,
            poll_ms=180,
        )
        new_height = page.evaluate("document.body.scrollHeight")
        new_cards = page.locator(CARD_SELECTOR).count()
        at_bottom = bool(
            page.evaluate("Math.ceil(window.innerHeight + window.scrollY) >= document.body.scrollHeight - 4")
        )
        if grew or new_height > last_height or new_cards > last_cards:
            last_height = new_height
            last_cards = new_cards
            stagnant = 0
        else:
            stagnant += 1
            if stagnant >= 3 or (at_bottom and stagnant >= 2):
                break

    js_collect = f"""() => {{
        let cards = document.querySelectorAll('{CARD_SELECTOR}');
        if (cards.length === 0) {{
            cards = Array.from(document.querySelectorAll('div')).filter(d => {{
                let t = d.innerText || "";
                return t.length > 20 && t.length < 600 && /6E[-\\s]?\\d{{2,4}}/i.test(t) && (t.includes('₹') || t.includes('Rs'));
            }});
        }}
        return Array.from(cards).map(card => {{
            let fnEl = card.querySelector('.flight-number, div[class*="flight-number"]');
            return {{
                text: card.innerText || "",
                fn_text: fnEl ? fnEl.innerText : ""
            }};
        }});
    }}"""

    raw_cards = page.evaluate(js_collect)
    flight_list = parse_indigo_cards(raw_cards, origin, dest, window_days)

    if not flight_list:
        page_text = (page.locator("body").inner_text() or "").lower()
        if "we are unable to find flights" in page_text:
            print(f"ℹ️ IndiGo officially returned no flights for T+{window_days}. Logging NULL.", flush=True)
            return "EMPTY"
        print("⚠️ Elements found but extraction missed them. Retrying extract once...", flush=True)
        human_settle(page, 1000, 1500)
        raw_cards = page.evaluate(js_collect)
        flight_list = parse_indigo_cards(raw_cards, origin, dest, window_days)

    if not flight_list:
        raise RuntimeError("Zero valid flights extracted (DOM render failure or undetected block).")

    print(f"✅ Extracted {len(flight_list)} direct IndiGo flights!", flush=True)
    return flight_list


def run_indigo_pipeline() -> int:
    install_winerror6_hooks()
    setup_scraper_logging()

    if not has_any_pending_slots(SOURCE_NAME, TOP_20_ROUTES, ADVANCE_WINDOWS, require_non_null=True):
        print(f"⏩ {SOURCE_NAME}: All 100/100 slots already collected today. Skipping browser launch.", flush=True)
        write_pipeline_status("DONE", reason="All slots already collected today", slots_scraped=0)
        return EXIT_OK

    managed = is_orchestrator_managed()
    print(
        f"Launching IndiGo Pipeline Scraper (Dynamic Waits + Profile Purging"
        f"{f' + Proactive Split/{MANAGED_BURST_SLOTS}' if managed else ''})...",
        flush=True,
    )

    user_data_dir = os.path.join(os.getcwd(), "indigo_browser_profile")
    routes_processed = 0
    slots_scraped_this_run = 0
    consecutive_soft_blocks = 0
    exit_code = EXIT_OK
    abort_run = False

    with sync_playwright() as p:
        context = launch_indigo_browser(p, user_data_dir)
        page = context.pages[0] if context.pages else context.new_page()

        try:
            for route_idx, route in enumerate(TOP_20_ROUTES):
                if abort_run:
                    break
                origin, dest = route.split("-")
                is_last_route = (route_idx == len(TOP_20_ROUTES) - 1)

                if all(is_already_scraped(route, w, SOURCE_NAME, require_non_null=True) for w in ADVANCE_WINDOWS):
                    print(f"\n⏩ Route {route} completely skipped (already scraped). Moving immediately to next.", flush=True)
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
                        print("🤝 [IndiGo] Cooperative yield requested by orchestrator. Closing cleanly...", flush=True)
                        write_pipeline_status(
                            "YIELDED",
                            reason="Cooperative yield requested by orchestrator",
                            slots_scraped=slots_scraped_this_run,
                        )
                        exit_code = EXIT_YIELDED
                        abort_run = True
                        break

                    if is_already_scraped(route, window, SOURCE_NAME, require_non_null=True):
                        print(f"⏩ IndiGo: {route} | T+{window} already collected today. Skipping.", flush=True)
                        continue

                    if managed and slots_scraped_this_run >= MANAGED_BURST_SLOTS:
                        reason = f"Proactive {slots_scraped_this_run}-slot split before 80-85 session wall"
                        print(
                            f"⏳ [IndiGo] {reason}. Resetting profile & yielding for {BURST_COOLDOWN_SECONDS // 60}m...",
                            flush=True,
                        )
                        try:
                            context.close()
                        except Exception:
                            pass
                        time.sleep(2.0)
                        reset_profile_directory(user_data_dir, label="IndiGo")
                        write_pipeline_status(
                            "COOLDOWN",
                            cooldown_seconds=BURST_COOLDOWN_SECONDS,
                            reason=reason,
                            slots_scraped=slots_scraped_this_run,
                        )
                        exit_code = EXIT_COOLDOWN
                        abort_run = True
                        break

                    scraped_any_window = True
                    success = False

                    for attempt in range(1, 3):
                        try:
                            records = scrape_indigo_route(page, origin, dest, window)

                            if records == "EMPTY":
                                save_null_slot("IndiGo", route, window, SOURCE_NAME)
                            elif records:
                                rows = [
                                    (
                                        r["airline"],
                                        r["route"],
                                        r["advance_window_days"],
                                        r["base_fare"],
                                        r["taxes_fees"],
                                        r["total_fare"],
                                        r["ota_source"],
                                        r["departure_time"],
                                        r["flight_number"],
                                    )
                                    for r in records
                                ]
                                save_fare_rows(rows)
                                print(f"💾 Successfully saved {len(rows)} records for T+{window}.", flush=True)

                            consecutive_soft_blocks = 0
                            slots_scraped_this_run += 1
                            success = True
                            break

                        except SoftBlockException as e:
                            print(
                                f"🛡️ Soft block detected (Attempt {attempt}): {e} Engaging defense protocols (Clearing Profile)...",
                                flush=True,
                            )
                            try:
                                context.close()
                            except Exception:
                                pass
                            time.sleep(2.5)
                            reset_profile_directory(user_data_dir, label="IndiGo")
                            if attempt == 1:
                                time.sleep(4.0)
                                print("🔄 Spinning up a fresh browser for retry...", flush=True)
                                context = launch_indigo_browser(p, user_data_dir)
                                page = context.pages[0] if context.pages else context.new_page()
                            else:
                                consecutive_soft_blocks += 1
                                if not (managed and consecutive_soft_blocks >= CONSECUTIVE_SOFT_BLOCK_LIMIT):
                                    time.sleep(4.0)
                                    context = launch_indigo_browser(p, user_data_dir)
                                    page = context.pages[0] if context.pages else context.new_page()

                        except Exception as e:
                            print(f"⚠️ Failed to scrape {route} (T+{window}): {e}", flush=True)
                            if attempt == 1:
                                time.sleep(4)

                    if not success and consecutive_soft_blocks >= CONSECUTIVE_SOFT_BLOCK_LIMIT and managed:
                        reason = f"IndiGo soft-block persisted ({consecutive_soft_blocks} slots after profile reset)"
                        print(
                            f"🛑 [IndiGo] {reason}. Yielding browser slot for {BLOCK_COOLDOWN_SECONDS // 60}m cooldown...",
                            flush=True,
                        )
                        write_pipeline_status(
                            "COOLDOWN",
                            cooldown_seconds=BLOCK_COOLDOWN_SECONDS,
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

                if scraped_any_window and not abort_run:
                    routes_processed += 1
                    if not is_last_route:
                        route_jitter = random.uniform(8.0, 13.0)
                        print(f"\n⏳ Route complete. Cooling down for {round(route_jitter, 1)}s before next route...", flush=True)
                        time.sleep(route_jitter)

                        if routes_processed % 3 == 0:
                            print("\n🔄 Batch limit reached (3 routes). Purging profile to drop WAF tracking...", flush=True)
                            try:
                                context.close()
                            except Exception:
                                pass
                            time.sleep(2.5)
                            reset_profile_directory(user_data_dir, label="IndiGo")
                            time.sleep(4.0)
                            context = launch_indigo_browser(p, user_data_dir)
                            page = context.pages[0] if context.pages else context.new_page()
        finally:
            try:
                context.close()
            except Exception:
                pass

    if exit_code == EXIT_OK:
        write_pipeline_status("DONE", reason="Pass complete", slots_scraped=slots_scraped_this_run)
        print("\n🎉 IndiGo Pipeline Batch Scraping Complete!", flush=True)
    return exit_code


if __name__ == "__main__":
    sys.exit(run_indigo_pipeline())