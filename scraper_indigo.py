from playwright.sync_api import sync_playwright
from datetime import datetime, timedelta, timezone
import sqlite3
import random
import time
import os
import sys
import threading
import shutil

IST = timezone(timedelta(hours=5, minutes=30))

# --- HOTFIX FOR WinError 6 ---
original_excepthook = threading.excepthook
def suppress_winerror6_excepthook(args):
    if issubclass(args.exc_type, OSError) and getattr(args.exc_value, 'winerror', None) == 6:
        pass
    else:
        original_excepthook(args)
threading.excepthook = suppress_winerror6_excepthook

original_sys_excepthook = sys.excepthook
def suppress_winerror6_sys_excepthook(exc_type, exc_value, exc_traceback):
    if issubclass(exc_type, OSError) and getattr(exc_value, 'winerror', None) == 6:
        pass
    else:
        original_sys_excepthook(exc_type, exc_value, exc_traceback)
sys.excepthook = suppress_winerror6_sys_excepthook
# -----------------------------


class SoftBlockException(Exception):
    """Custom exception raised when IndiGo's WAF soft-blocks the session."""
    pass


def ensure_raw_fares_table(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS raw_fares (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            airline TEXT, route TEXT, advance_window_days INTEGER,
            base_fare REAL, taxes_fees REAL, total_fare REAL,
            ota_source TEXT, departure_time TEXT, flight_no TEXT
        )
    """)


def reset_profile_directory(profile_dir):
    """Nukes the user profile directory to eliminate tracking history upon block."""
    if os.path.exists(profile_dir):
        try:
            shutil.rmtree(profile_dir, ignore_errors=True)
            print("🗑️ Reset IndiGo profile directory for a clean fingerprint.", flush=True)
        except Exception as e:
            print(f"⚠️ Failed to delete profile directory: {e}", flush=True)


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
                AND total_fare IS NOT NULL
                AND date(timestamp) = date(datetime('now', '+5 hours', '+30 minutes'))
            """, (route, window, source))
            return c.fetchone()[0] > 0
        except sqlite3.OperationalError:
            return False


def launch_indigo_browser(p, user_data_dir):
    """Helper function to cleanly launch/relaunch the browser context."""
    return p.chromium.launch_persistent_context(
        user_data_dir=user_data_dir,
        channel="chrome",
        headless=False,
        viewport={"width": 1920, "height": 1080},
        args=[
            "--disable-blink-features=AutomationControlled",
            "--start-maximized",
            "--test-type"
        ],
        ignore_default_args=["--enable-automation"]
    )


def scrape_indigo_route(page, origin: str, dest: str, window_days: int):
    target_date = datetime.now(IST) + timedelta(days=window_days)
    target_yyyy_mm_dd = target_date.strftime("%Y-%m-%d")
    display_date = target_date.strftime("%d/%m/%Y")

    print(f"\n--- IndiGo Scraping: {origin} -> {dest} | T+{window_days} Days ({display_date}) ---", flush=True)

    # 1. Load Homepage
    page.goto("https://www.goindigo.in/", wait_until="domcontentloaded", timeout=60000)
    time.sleep(4)

    # Nuke Cookie Banners and Promos via JS
    page.evaluate("""() => {
        let overlays = document.querySelectorAll('.cookie-policy, [class*="cookie"], [class*="overlay"], .loginModal');
        overlays.forEach(el => el.remove());
        document.body.style.overflow = 'auto';
    }""")
    time.sleep(1)

    # Ensure 'One Way' trip type is active
    try:
        page.locator("label:has-text('One Way'), input[value='one-way']").first.click(force=True, timeout=2000)
    except Exception:
        pass

    # 2. Select Origin
    print(f"📍 Selecting Origin: {origin}...", flush=True)
    page.locator("div[class*='search-widget-form-body__from']").first.click(force=True)
    time.sleep(1)

    page.keyboard.press("Control+A")
    page.keyboard.press("Backspace")
    page.keyboard.type(origin, delay=150)
    time.sleep(1.5)

    origin_item = page.locator(f"div.city-selection__list-item:has-text('{origin}')").first
    origin_item.wait_for(state="attached", timeout=5000)
    origin_item.click(force=True)
    time.sleep(1.2)

    # 3. Select Destination
    print(f"📍 Selecting Destination: {dest}...", flush=True)
    page.locator("div[class*='search-widget-form-body__to']").first.click(force=True)
    time.sleep(1)

    page.keyboard.press("Control+A")
    page.keyboard.press("Backspace")
    page.keyboard.type(dest, delay=150)
    time.sleep(1.5)

    dest_item = page.locator(f"div.city-selection__list-item:has-text('{dest}')").first
    dest_item.wait_for(state="attached", timeout=5000)
    dest_item.click(force=True)
    time.sleep(1.2)

    # 4. Select Departure Date
    print(f"📅 Selecting Date: {display_date} (target code: {target_yyyy_mm_dd})...", flush=True)

    page.locator("div[class*='search-widget-form-body__departure']").first.click(force=True)
    time.sleep(1.5)

    date_clicked = False
    for month_flip in range(6):
        target_cell = page.locator(f"div[data-date='{target_yyyy_mm_dd}']")
        if target_cell.count() > 0 and target_cell.first.is_visible():
            target_cell.first.click(force=True)
            date_clicked = True
            break

        next_btn_icon = page.locator("button.rdrNextButton:nth-of-type(2) i, button[aria-label='Next Month'] i").first
        if next_btn_icon.is_visible():
            next_btn_icon.click(force=True)
            time.sleep(1.5)
        else:
            clicked_js = page.evaluate("""() => {
                let btn = document.querySelector('button.rdrNextButton:nth-of-type(2) i') || document.querySelector('button[aria-label="Next Month"] i');
                if (btn) { btn.click(); return true; }
                return false;
            }""")
            if not clicked_js:
                break
            time.sleep(1.5)

    if not date_clicked:
        raise RuntimeError(f"Could not locate calendar day {target_yyyy_mm_dd} in picker.")
    time.sleep(1.2)

    # 5. Submit Search
    print("🚀 Submitting Search...", flush=True)
    page.locator("button.skyplus-button--filled-primary").first.click(force=True)

    # 6. Wait for Results Page & Prices to Render
    print("⏳ Waiting for flight selection page...", flush=True)
    try:
        # Wait for either valid cards OR the 'X' airplane soft-block image
        page.wait_for_selector("div[class*='fare-accordion'], div[class*='srp__search-result'], div[class*='flight-card'], img[alt='no flight found']", timeout=45000)
    except Exception:
        try:
            page_text = page.locator("body").inner_text().lower()
        except Exception:
            page_text = ""
        if "we are unable to find flights" in page_text:
            print(f"ℹ️ IndiGo officially returned no flights for T+{window_days}. Logging NULL.", flush=True)
            return "EMPTY"
        raise SoftBlockException("Timed out waiting for IndiGo results (hang or undetected WAF block).")

    time.sleep(3)

    # --- SOFT BLOCK DETECTION ---
    if page.locator("img[alt='no flight found']").is_visible():
        raise SoftBlockException("IndiGo WAF Soft Block (Airplane X icon) detected.")

    print("📜 Scrolling to load all rendered flight cards...", flush=True)
    for _ in range(6):
        page.evaluate("window.scrollBy(0, 800);")
        time.sleep(1.2)

    # 7. Extract Flight Cards
    js_extract = f"""
    () => {{
        let records = [];
        let cards = document.querySelectorAll('div[class*="fare-accordion"], div[class*="srp__search-result"], div[class*="flight-card"], div[class*="card-item"]');
        
        if (cards.length === 0) {{
            let allDivs = document.querySelectorAll('div');
            cards = Array.from(allDivs).filter(d => (d.innerText || "").length < 600 && /6E[-\\s]?\\d{{3,4}}/i.test(d.innerText) && (d.innerText.includes('₹') || d.innerText.includes('Rs')));
        }}

        cards.forEach(card => {{
            let cardText = card.innerText || "";
            if (!cardText.includes('₹') && !cardText.includes('Rs')) return;

            let flightNumEl = card.querySelector('.flight-number, div[class*="flight-number"]');
            let flightNum = flightNumEl ? flightNumEl.innerText.replace(/\\s+/g, ' ').trim() : "";
            if (!flightNum) {{
                let m = cardText.match(/6E[-\\s]?\\d{{3,4}}/i);
                flightNum = m ? m[0].replace(' ', '-') : "6E-IndiGo";
            }} else {{
                flightNum = flightNum.replace(' ', '-');
            }}

            let times = cardText.match(/\\b(\\d{{2}}:\\d{{2}})\\b/g) || [];
            let departureTime = times.length > 0 ? times[0] : "";

            let priceMatches = cardText.match(/[₹|Rs]\\s*([\\d,]+)/g) || [];
            let cleanPrices = priceMatches.map(p => parseInt(p.replace(/[^0-9]/g, ''))).filter(p => p > 1500 && p < 100000);

            if (cleanPrices.length > 0) {{
                let totalFare = Math.min(...cleanPrices);
                records.push({{
                    airline: "IndiGo",
                    flight_number: flightNum,
                    departure_time: departureTime,
                    total_fare: totalFare
                }});
            }}
        }});
        return records;
    }}
    """

    raw_flights = page.evaluate(js_extract)

    # If extraction found zero flights, double-check if it's genuinely an empty matrix (no cards)
    if not raw_flights:
        page_text = page.locator("body").inner_text().lower()
        if "we are unable to find flights" in page_text:
            print(f"ℹ️ IndiGo officially returned no flights for T+{window_days}. Logging NULL.", flush=True)
            return "EMPTY"
        else:
            print("⚠️ Elements found but extraction missed them. Retrying scroll/extract once...", flush=True)
            time.sleep(2)
            raw_flights = page.evaluate(js_extract)

    unique_flights = {}
    for f in raw_flights:
        key = f"{f['flight_number']}_{f['departure_time']}_{f['total_fare']}"
        if key not in unique_flights:
            total = f["total_fare"]
            base = round(total * 0.85, 2)
            taxes = round(total * 0.15, 2)
            unique_flights[key] = {
                "airline": f["airline"],
                "flight_number": f["flight_number"],
                "route": f"{origin}-{dest}",
                "advance_window_days": window_days,
                "departure_time": f["departure_time"],
                "base_fare": base,
                "taxes_fees": taxes,
                "total_fare": total,
                "travel_date": display_date,
                "ota_source": "IndiGo Direct"
            }

    flight_list = list(unique_flights.values())
    if not flight_list:
        raise RuntimeError("Zero valid flights extracted (DOM render failure or undetected block).")

    print(f"✅ Extracted {len(flight_list)} direct IndiGo flights!", flush=True)
    return flight_list


def run_indigo_pipeline():
    advance_windows = [1, 7, 15, 30, 45]
    top_20_routes = [
        "DEL-BOM", "BOM-DEL", "DEL-BLR", "BLR-DEL",
        "BOM-BLR", "BLR-BOM", "DEL-HYD", "HYD-DEL",
        "DEL-CCU", "CCU-DEL", "DEL-GOI", "BOM-GOI",
        "DEL-MAA", "MAA-DEL", "BOM-MAA", "MAA-BOM",
        "BLR-HYD", "HYD-BLR", "DEL-AMD", "AMD-DEL"
    ]

    print("Launching IndiGo Pipeline Scraper (WAF Resilience Mode with Profile Purging)...", flush=True)

    user_data_dir = os.path.join(os.getcwd(), "indigo_browser_profile")
    routes_processed = 0

    with sync_playwright() as p:
        context = launch_indigo_browser(p, user_data_dir)
        page = context.pages[0] if context.pages else context.new_page()

        try:
            for route_idx, route in enumerate(top_20_routes):
                origin, dest = route.split("-")
                is_last_route = (route_idx == len(top_20_routes) - 1)

                print(f"\n==================================================", flush=True)
                print(f"🛫 STARTING ROUTE: {route}", flush=True)
                print(f"==================================================", flush=True)

                scraped_any_window = False

                for win_idx, window in enumerate(advance_windows):
                    is_last_window = (win_idx == len(advance_windows) - 1)

                    if is_already_scraped(route, window, "IndiGo Direct"):
                        print(f"⏩ IndiGo: {route} | T+{window} already collected today. Skipping.", flush=True)
                        continue

                    scraped_any_window = True
                    success = False

                    for attempt in range(1, 3):
                        try:
                            records = scrape_indigo_route(page, origin, dest, window)

                            with sqlite3.connect("airfare_index.db", timeout=30) as conn:
                                ensure_raw_fares_table(conn)

                                if records == "EMPTY":
                                    conn.execute('''
                                        INSERT INTO raw_fares (timestamp, airline, route, advance_window_days, base_fare, taxes_fees, total_fare, ota_source, departure_time, flight_no)
                                        VALUES (datetime('now', '+5 hours', '+30 minutes'), ?, ?, ?, NULL, NULL, NULL, ?, ?, NULL)
                                    ''', ("IndiGo", route, window, "IndiGo Direct", None))
                                elif records:
                                    rows = [
                                        (
                                            r["airline"], r["route"], r["advance_window_days"],
                                            r["base_fare"], r["taxes_fees"], r["total_fare"],
                                            r["ota_source"], r["departure_time"], r["flight_number"]
                                        )
                                        for r in records
                                    ]
                                    conn.executemany("""
                                        INSERT INTO raw_fares (timestamp, airline, route, advance_window_days, base_fare, taxes_fees, total_fare, ota_source, departure_time, flight_no)
                                        VALUES (datetime('now', '+5 hours', '+30 minutes'), ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                    """, rows)

                                conn.commit()

                            if records != "EMPTY":
                                print(f"💾 Successfully saved {len(records)} records for T+{window}.", flush=True)

                            success = True
                            break

                        except SoftBlockException as e:
                            # --- PURGE PROFILE ON SOFT BLOCK ---
                            print(f"🛡️ Soft block detected (Attempt {attempt}): {e} Engaging defense protocols (Clearing Profile)...", flush=True)
                            try:
                                context.close()
                            except Exception:
                                pass
                            time.sleep(3)
                            reset_profile_directory(user_data_dir)
                            time.sleep(5)
                            print("🔄 Spinning up a fresh browser for retry...", flush=True)
                            context = launch_indigo_browser(p, user_data_dir)
                            page = context.pages[0] if context.pages else context.new_page()

                        except Exception as e:
                            print(f"⚠️ Failed to scrape {route} (T+{window}): {e}", flush=True)
                            if attempt == 1:
                                time.sleep(5)

                    if success and not is_last_window:
                        jitter = random.uniform(4.0, 7.0)
                        print(f"⏳ Cooling down for {round(jitter, 1)}s...", flush=True)
                        time.sleep(jitter)

                if scraped_any_window:
                    routes_processed += 1
                    if not is_last_route:
                        route_jitter = random.uniform(10.0, 15.0)
                        print(f"\n⏳ Route complete. Cooling down for {round(route_jitter, 1)}s before next route...", flush=True)
                        time.sleep(route_jitter)

                        # --- BATCH RESTART EVERY 3 ROUTES TO SHED TRACKING ---
                        if routes_processed > 0 and routes_processed % 3 == 0:
                            print("\n🔄 Batch limit reached (3 routes). Purging profile to drop WAF tracking...", flush=True)
                            try:
                                context.close()
                            except Exception:
                                pass
                            time.sleep(3)
                            reset_profile_directory(user_data_dir)
                            time.sleep(5)
                            context = launch_indigo_browser(p, user_data_dir)
                            page = context.pages[0] if context.pages else context.new_page()
                else:
                    print(f"\n⏩ Route {route} completely skipped (already scraped). Moving immediately to next.", flush=True)

        finally:
            try:
                context.close()
            except Exception:
                pass

    print("\n🎉 IndiGo Pipeline Batch Scraping Complete!", flush=True)


if __name__ == "__main__":
    run_indigo_pipeline()
    os._exit(0)