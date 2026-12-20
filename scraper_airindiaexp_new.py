import sqlite3
from patchright.sync_api import sync_playwright
from datetime import datetime, timedelta, timezone
import time
import os
import re
import random

IST = timezone(timedelta(hours=5, minutes=30))
WAF_RESET_THRESHOLD = 2          # 2 continuous WAF blocks/stalls -> full WAF browser reset
SKELETON_TIMEOUT_THRESHOLD = 2   # 2 continuous 35s skeleton hangs -> treat as silent WAF block
COOLDOWN_SECONDS = 30 * 60       # 30 minutes straight if error persists after WAF reset
MAX_COOLDOWNS_PER_RUN = 8


class WafBlockException(Exception):
    """Raised when Air India Express triggers 'Take a Break' or silent WAF skeleton stalling."""
    pass


def ensure_raw_fares_table(conn):
    conn.execute('''
        CREATE TABLE IF NOT EXISTS raw_fares (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            airline TEXT, route TEXT, advance_window_days INTEGER,
            base_fare REAL, taxes_fees REAL, total_fare REAL,
            ota_source TEXT, departure_time TEXT, flight_no TEXT
        )
    ''')


def is_already_scraped(route, window, source):
    if os.environ.get("FORCE_RESCRAPE") == "1":
        return False
    if not os.path.exists('airfare_index.db'):
        return False
    with sqlite3.connect('airfare_index.db', timeout=30) as conn:
        c = conn.cursor()
        try:
            c.execute("""
                SELECT COUNT(*) FROM raw_fares 
                WHERE route = ? AND advance_window_days = ? AND ota_source = ? 
                AND date(timestamp) = date(datetime('now', '+5 hours', '+30 minutes'))
            """, (route, window, source))
            return c.fetchone()[0] > 0
        except sqlite3.OperationalError:
            return False


def clear_browser_data(page):
    try:
        client = page.context.new_cdp_session(page)
        client.send('Network.clearBrowserCookies')
        client.send('Network.clearBrowserCache')
        page.evaluate("window.localStorage.clear(); window.sessionStorage.clear();")
        print("🧹 CDP: Cleared poisoned browser session storage and Akamai cookies.", flush=True)
    except Exception:
        pass


def click_red_zone_while_loading(page, max_timeout=35.0):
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

    print(f"🖱️ [Red-Zone Clicker] Started! Zone bounds: X[{x_min}..{x_max}], Y[{y_min}..{y_max}] (Viewport: {w}x{h})", flush=True)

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
        print(f"  🖱️ [Click #{click_count:02d} | +{elapsed_now:.2f}s] Coords: ({curr_x}, {curr_y}) | Hold: {hold_ms}ms | Next Delay: {delay_ms}ms | State: SKELETAL_LOADING", flush=True)

        time.sleep(delay_duration)

    print(f"⚠️ [Red-Zone Clicker] Timed out after {max_timeout}s.", flush=True)
    return "TIMEOUT"


def extract_flights(page, origin, dest):
    results = []
    seen_flight_numbers = set()

    page.wait_for_timeout(1000)
    text = page.evaluate("() => document.body ? document.body.innerText : ''")

    if "Nearby Airports" in text:
        text = text.split("Nearby Airports")[0]

    lines = [l.strip() for l in text.split('\n') if l.strip()]

    for i, line in enumerate(lines):
        if "Flight Details" in line:
            if i == 0:
                continue
            flight_num_line = lines[i - 1]
            if not re.match(r'^(IX|I5|AI)\s?\d{2,5}', flight_num_line):
                continue

            flight_number = flight_num_line.replace(" ", "-")
            if flight_number in seen_flight_numbers:
                continue

            times = [lines[j] for j in range(max(0, i - 8), i) if re.match(r'^\d{2}:\d{2}$', lines[j])]
            if not times:
                continue
            dep_time = times[0]

            price_line = None
            for j in range(i + 1, min(i + 6, len(lines))):
                if '₹' in lines[j] or 'INR' in lines[j] or re.match(r'^[\d,]+$', lines[j].replace('₹', '').strip()):
                    price_line = lines[j]
                    break

            if not price_line:
                continue

            try:
                total_fare = float(re.sub(r'[^\d.]', '', price_line))
                if not (1500 < total_fare < 75000):
                    continue
            except Exception:
                continue

            seen_flight_numbers.add(flight_number)
            results.append({
                "airline": "Air India Express",
                "flight_number": flight_number,
                "route": f"{origin}-{dest}",
                "base_fare": round(total_fare * 0.85, 2),
                "taxes_fees": round(total_fare * 0.15, 2),
                "total_fare": total_fare,
                "ota_source": "Air India Express Direct",
                "departure_time": dep_time
            })

    return results


def sleep_30_min_circuit_breaker(reason: str):
    resume_ist = (datetime.now(IST) + timedelta(seconds=COOLDOWN_SECONDS)).strftime("%H:%M:%S IST")
    print("\n" + "=" * 65, flush=True)
    print(f"🛑 [AIR INDIA EXPRESS CIRCUIT BREAKER] {reason}", flush=True)
    print(f"💤 Browser closed. Resting 30 minutes straight until {resume_ist}...", flush=True)
    print("=" * 65 + "\n", flush=True)
    time.sleep(COOLDOWN_SECONDS)
    print("⏰ [AIR INDIA EXPRESS CIRCUIT BREAKER] 30-minute rest complete! Relaunching fresh browser...", flush=True)


def run_airindia_express_scraper():
    advance_windows = [1, 7, 15, 30, 45]
    top_20_routes = [
        "DEL-BOM", "BOM-DEL", "DEL-BLR", "BLR-DEL",
        "BOM-BLR", "BLR-BOM", "DEL-HYD", "HYD-DEL",
        "DEL-CCU", "CCU-DEL", "DEL-GOI", "BOM-GOI",
        "DEL-MAA", "MAA-DEL", "BOM-MAA", "MAA-BOM",
        "BLR-HYD", "HYD-BLR", "DEL-AMD", "AMD-DEL"
    ]

    print("Launching Native Air India Express (Direct URL + Live Click Telemetry + 30-Min Circuit Breaker)...", flush=True)

    consecutive_waf_blocks = 0
    consecutive_skeleton_timeouts = 0
    waf_defense_attempted = False
    cooldowns_used = 0
    abort_run = False

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)

        for route_idx, route in enumerate(top_20_routes):
            if abort_run:
                break
            origin, dest = route.split("-")
            is_last_route = (route_idx == len(top_20_routes) - 1)

            for win_idx, window in enumerate(advance_windows):
                if abort_run:
                    break
                is_last_slot = is_last_route and (win_idx == len(advance_windows) - 1)

                if is_already_scraped(route, window, "Air India Express Direct"):
                    print(f"Skipping Air India Express: {route} | T+{window} already collected today.", flush=True)
                    continue

                future_date_obj = datetime.now(IST) + timedelta(days=window)
                target_iso = future_date_obj.strftime("%Y-%m-%d")

                print(f"\n--- Air India Express Scraping: {route} | T+{window} Days ({target_iso}) ---", flush=True)

                slot_done = False
                while not slot_done and not abort_run:
                    for attempt in range(1, 3):
                        context = browser.new_context(viewport={"width": 1920, "height": 1080})
                        page = context.new_page()

                        try:
                            # Step 1: Prime cookies on homepage
                            page.goto("https://www.airindiaexpress.com/", wait_until="domcontentloaded", timeout=60000)
                            page.wait_for_timeout(2500)

                            # Step 2: Direct URL Injection
                            search_url = f"https://www.airindiaexpress.com/flight-availability?/{origin}/{dest}/{target_iso}/N/1/0/0/0/0/0/0/O/N/INR/ST/0"
                            print("🔗 Navigating directly to search URL...", flush=True)
                            page.goto(search_url, wait_until="commit", timeout=60000)

                            # Step 3: Continuous Red-Zone Clicking while skeleton loads
                            result_state = click_red_zone_while_loading(page, max_timeout=35.0)
                            page.wait_for_timeout(800)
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
                                page.wait_for_timeout(800)
                                text = page.evaluate("() => document.body ? document.body.innerText : ''")
                                lower_text = text.lower()

                                if reload_state == "WAF_BLOCKED" or "take a break" in lower_text or "search after some time" in lower_text:
                                    raise WafBlockException("WAF Rate Limit Block ('Take a Break') persisted after reload.")

                                # If reload timed out on skeleton, still try extraction once (catches late renders)
                                if reload_state == "TIMEOUT":
                                    late_flights = extract_flights(page, origin, dest)
                                    if not late_flights:
                                        raise WafBlockException("WAF skeleton timeout after 'Take a Break' reload.")

                            if "we couldn't find any flights" in lower_text or "no flights scheduled" in lower_text:
                                print(f"Info: Air India Express does not operate flights on {route} for T+{window}.", flush=True)
                                with sqlite3.connect('airfare_index.db', timeout=30) as conn:
                                    ensure_raw_fares_table(conn)
                                    conn.execute('''
                                        INSERT INTO raw_fares (timestamp, airline, route, advance_window_days, base_fare, taxes_fees, total_fare, ota_source, departure_time, flight_no)
                                        VALUES (datetime('now', '+5 hours', '+30 minutes'), ?, ?, ?, NULL, NULL, NULL, ?, NULL, NULL)
                                    ''', ("Air India Express", route, window, "Air India Express Direct"))
                                    conn.commit()
                                consecutive_waf_blocks = 0
                                consecutive_skeleton_timeouts = 0
                                waf_defense_attempted = False
                                try:
                                    context.close()
                                except Exception:
                                    pass
                                slot_done = True
                                break

                            # Step 5: Extract
                            flights = extract_flights(page, origin, dest)

                            if flights:
                                print(f"✅ Success: Air India Express {route} | T+{window} captured {len(flights)} flights (Attempt {attempt}).", flush=True)
                                with sqlite3.connect('airfare_index.db', timeout=30) as conn:
                                    ensure_raw_fares_table(conn)
                                    conn.executemany('''
                                        INSERT INTO raw_fares (timestamp, airline, route, advance_window_days, base_fare, taxes_fees, total_fare, ota_source, departure_time, flight_no)
                                        VALUES (datetime('now', '+5 hours', '+30 minutes'), ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                    ''', [
                                        (
                                            f['airline'], f['route'], window,
                                            f['base_fare'], f['taxes_fees'], f['total_fare'],
                                            f['ota_source'], f['departure_time'], f['flight_number']
                                        )
                                        for f in flights
                                    ])
                                    conn.commit()
                                consecutive_waf_blocks = 0
                                consecutive_skeleton_timeouts = 0
                                waf_defense_attempted = False
                                try:
                                    context.close()
                                except Exception:
                                    pass
                                slot_done = True
                                break
                            else:
                                # Detect silent WAF skeleton stalls
                                if result_state == "TIMEOUT":
                                    consecutive_skeleton_timeouts += 1
                                    if consecutive_waf_blocks > 0 or waf_defense_attempted or consecutive_skeleton_timeouts >= SKELETON_TIMEOUT_THRESHOLD:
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
                            try:
                                context.close()
                            except Exception:
                                pass

                            if waf_defense_attempted:
                                if cooldowns_used >= MAX_COOLDOWNS_PER_RUN:
                                    print("❌ Max 30-min cooldowns reached for Air India Express today. Exiting cleanly.", flush=True)
                                    abort_run = True
                                    break

                                try:
                                    browser.close()
                                except Exception:
                                    pass

                                cooldowns_used += 1
                                sleep_30_min_circuit_breaker(
                                    f"WAF block persisted even after full WAF browser reset (Cooldown {cooldowns_used}/{MAX_COOLDOWNS_PER_RUN})."
                                )
                                consecutive_waf_blocks = 0
                                consecutive_skeleton_timeouts = 0
                                waf_defense_attempted = False
                                browser = p.chromium.launch(headless=False)
                                break

                            elif consecutive_waf_blocks >= WAF_RESET_THRESHOLD:
                                print("🛡️ 2 continuous WAF blocks! Executing full WAF defense (hard browser restart + 30s reset)...", flush=True)
                                try:
                                    browser.close()
                                except Exception:
                                    pass
                                time.sleep(30)
                                browser = p.chromium.launch(headless=False)
                                consecutive_skeleton_timeouts = 0
                                waf_defense_attempted = True
                                break

                            else:
                                time.sleep(14)

                        except Exception as e:
                            print(f"⚠️ Warning: Air India Express {route} T+{window} Attempt {attempt} failed: {e}", flush=True)
                            try:
                                context.close()
                            except Exception:
                                pass
                            if attempt == 1:
                                time.sleep(4)
                    else:
                        slot_done = True

                if not abort_run and not is_last_slot:
                    print("⏳ Inter-window pause (4s)...", flush=True)
                    time.sleep(random.uniform(3.5, 5.0))

        try:
            browser.close()
        except Exception:
            pass
        print("\n🎉 Air India Express Database Scraping Complete!", flush=True)


if __name__ == "__main__":
    run_airindia_express_scraper()
