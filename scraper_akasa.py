from playwright.sync_api import sync_playwright
from datetime import datetime, timedelta, timezone
import sqlite3
import re
import time
import os

IST = timezone(timedelta(hours=5, minutes=30))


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


def log_null_akasa_slot(route, window):
    with sqlite3.connect('airfare_index.db', timeout=30) as conn:
        ensure_raw_fares_table(conn)
        conn.execute('''
            INSERT INTO raw_fares (timestamp, airline, route, advance_window_days, base_fare, taxes_fees, total_fare, ota_source, departure_time, flight_no)
            VALUES (datetime('now', '+5 hours', '+30 minutes'), ?, ?, ?, NULL, NULL, NULL, ?, NULL, NULL)
        ''', ("Akasa Air", route, window, "Akasa Direct"))
        conn.commit()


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


def is_no_flights_page(page):
    """Detects Akasa's 'No flights found / Try a different date' or sold-out state."""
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
        return any(
            phrase in lower_body
            for phrase in ("no flights found", "no flights", "try a different date", "sold out")
        )
    except Exception:
        return False


def matches_strict_route(raw_text, origin, dest):
    """Checks scraped flight card text to ensure it strictly matches origin -> dest."""
    if not raw_text:
        return False
    snippet = raw_text[:350]
    upper_txt = snippet.upper()
    lower_txt = snippet.lower()

    # Discard alternate airports unless explicitly requested
    alt_codes = {"NMI", "HDO", "GOX"} - {origin, dest}
    for code in alt_codes:
        if re.search(rf'\b{code}\b', upper_txt):
            return False
    if any(bad in lower_txt for bad in ("navi mumbai", "hindon", "ghaziabad")):
        return False

    orig_match = re.search(rf'\b{re.escape(origin)}\b', upper_txt)
    dest_match = re.search(rf'\b{re.escape(dest)}\b', upper_txt)
    return bool(orig_match and dest_match and orig_match.start() < dest_match.start())


def run_akasa_scraper():
    advance_windows = [1, 7, 15, 30, 45]
    top_20_routes = [
        "DEL-BOM", "BOM-DEL", "DEL-BLR", "BLR-DEL",
        "BOM-BLR", "BLR-BOM", "DEL-HYD", "HYD-DEL",
        "DEL-CCU", "CCU-DEL", "DEL-GOI", "BOM-GOI",
        "DEL-MAA", "MAA-DEL", "BOM-MAA", "MAA-BOM",
        "BLR-HYD", "HYD-BLR", "DEL-AMD", "AMD-DEL"
    ]

    # HARDCODED EXCLUSIONS
    # Akasa Air operates out of Manohar International (GOX), not Dabolim (GOI).
    unsupported_akasa_routes = [
        "DEL-GOI", "BOM-GOI"
    ]

    print("Launching Akasa Air Scraper (Resilient Card & Block Extraction)...", flush=True)

    user_data_dir = os.path.join(os.getcwd(), "akasa_browser_profile")

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=user_data_dir,
            channel="chrome",
            # Locked to headless=True because head-mode UI interaction is currently outdated.
            # Original toggle preserved for later debugging:
            # headless=(os.environ.get("HEADLESS_MODE") == "1"),
            headless=True,
            viewport={"width": 1920, "height": 1080},
            args=["--disable-blink-features=AutomationControlled", "--start-maximized"],
            ignore_default_args=["--enable-automation"]
        )

        page = context.pages[0] if context.pages else context.new_page()

        for route_idx, route in enumerate(top_20_routes):
            origin, dest = route.split("-")
            is_last_route = (route_idx == len(top_20_routes) - 1)

            if route in unsupported_akasa_routes:
                print(f"ℹ️ {route} is unsupported by Akasa (operates at GOX, not GOI). Logging NULL.", flush=True)
                for window in advance_windows:
                    if not is_already_scraped(route, window, "Akasa Direct"):
                        log_null_akasa_slot(route, window)
                continue

            for win_idx, window in enumerate(advance_windows):
                is_last_slot = is_last_route and (win_idx == len(advance_windows) - 1)

                if is_already_scraped(route, window, "Akasa Direct"):
                    print(f"⏩ Akasa: {route} | T+{window} already collected today. Skipping.", flush=True)
                    continue

                future_date_obj = datetime.now(IST) + timedelta(days=window)
                print(f"\n--- Akasa Scraping: {route} | T+{window} Days ---", flush=True)

                for attempt in range(1, 3):
                    try:
                        page.goto("https://www.akasaair.com/", wait_until="domcontentloaded", timeout=45000)
                        page.wait_for_timeout(3500)

                        try:
                            page.locator("button:has-text('Accept'), button:has-text('Got it'), button[aria-label='Close']").click(timeout=1500)
                        except Exception:
                            pass

                        # --- ORIGIN SELECTION ---
                        loc_from = page.locator("#From")
                        loc_from.click(force=True)
                        page.wait_for_timeout(500)
                        page.keyboard.press("Control+A")
                        page.keyboard.press("Backspace")
                        page.wait_for_timeout(500)
                        page.keyboard.type(origin, delay=150)
                        page.wait_for_timeout(2500)

                        origin_found = page.evaluate(f'''(iata) => {{
                            let els = Array.from(document.querySelectorAll('*')).filter(e => e.textContent.trim() === iata && e.children.length === 0);
                            for(let e of els) {{ if(e.closest('div, ul, li')) {{ e.click(); return true; }} }}
                            return false;
                        }}''', origin)

                        if not origin_found:
                            raise Exception(f"Origin {origin} dropdown item not found.")

                        page.wait_for_timeout(2000)

                        # --- DESTINATION SELECTION ---
                        loc_to = page.locator("#To")
                        loc_to.click(force=True)
                        page.wait_for_timeout(500)
                        page.keyboard.press("Control+A")
                        page.keyboard.press("Backspace")
                        page.keyboard.type(dest, delay=150)
                        page.wait_for_timeout(2500)

                        dest_found = page.evaluate(f'''(iata) => {{
                            let els = Array.from(document.querySelectorAll('*')).filter(e => e.textContent.trim() === iata && e.children.length === 0);
                            for(let e of els) {{ if(e.closest('div, ul, li')) {{ e.click(); return true; }} }}
                            return false;
                        }}''', dest)

                        if not dest_found:
                            raise Exception(f"Destination {dest} dropdown item not found.")

                        page.wait_for_timeout(1500)

                        # --- DATE PICKER SLIDER (FIXED) ---
                        page.get_by_placeholder(re.compile(r"Departure date", re.I)).click(force=True)
                        page.wait_for_timeout(1500)

                        target_month_year = future_date_obj.strftime("%B %Y")
                        target_day = str(int(future_date_obj.strftime("%d")))

                        for _ in range(6):
                            displayed_months = page.locator(".react-datepicker__current-month").all_inner_texts()
                            if any(target_month_year in m.strip() for m in displayed_months):
                                break

                            try:
                                page.locator('button.react-datepicker__navigation--next, button[aria-label="Next Month"]').first.click(timeout=2000)
                            except Exception:
                                page.evaluate('''() => {
                                    let nextBtn = document.querySelector('button.react-datepicker__navigation--next, button[aria-label="Next Month"]');
                                    if (nextBtn) nextBtn.click();
                                }''')
                            page.wait_for_timeout(800)

                        # --- ROBUST DOM CLICK LOGIC FOR AKASA DATEPICKER (FIXED) ---
                        js_click_logic = f"""
                        () => {{
                            let targetDay = '{target_day}';
                            let targetMonth = '{future_date_obj.strftime("%B")}';
                            let targetYear = '{future_date_obj.year}';
                            
                            // Matches: "Choose Friday, October 30th, 2026"
                            let regex = new RegExp(targetMonth + ' ' + targetDay + '(st|nd|rd|th)?,?\\\\s+' + targetYear, 'i');
                            
                            // Exclude disabled dates and dates from adjacent overflowing months
                            let cells = document.querySelectorAll('.react-datepicker__day:not(.react-datepicker__day--outside-month)');
                            
                            for (let c of cells) {{
                                let aria = c.getAttribute('aria-label') || '';
                                if (regex.test(aria)) {{
                                    c.click();
                                    return true;
                                }}
                                
                                // Fallback checking the rendered inner text inside the cell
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

                        page.wait_for_timeout(1000)

                        page.get_by_text("Search Flights").first.click(force=True)

                        # --- RESULTS RENDERING WAIT ---
                        flights_loaded = False
                        for _ in range(30):
                            try:
                                if is_no_flights_page(page):
                                    log_null_akasa_slot(route, window)
                                    print(f"ℹ️ Akasa officially returned no flights for T+{window}. Logging NULL.", flush=True)
                                    flights_loaded = "EMPTY"
                                    break

                                # Wait for actual flight cards or QP flight numbers (ignores 7-day date strip ₹ prices)
                                card_count = page.locator(
                                    'div[id*="destinationsAccordion"], '
                                    'div[data-testid*="destinationsAccordion"], '
                                    'div[aria-label="flight card"]'
                                ).count()
                                if card_count > 0:
                                    flights_loaded = True
                                    break

                                body_text = page.locator("body").inner_text()
                                if re.search(r'\bQP\s*\d{3,4}\b', body_text, re.IGNORECASE):
                                    flights_loaded = True
                                    break
                            except Exception:
                                pass
                            page.wait_for_timeout(1000)

                        if not flights_loaded:
                            raise Exception("Flight results failed to render.")

                        if flights_loaded == "EMPTY":
                            break

                        page.wait_for_timeout(2000)

                        # --- EXTRACTION WITH 1-TIME RELOAD FALLBACK ---
                        final_flights = []
                        confirmed_empty = False
                        for extract_retry in range(2):
                            if is_no_flights_page(page):
                                log_null_akasa_slot(route, window)
                                print(f"ℹ️ Akasa officially returned no flights for T+{window}. Logging NULL.", flush=True)
                                confirmed_empty = True
                                break

                            valid_flights = page.evaluate("""() => {
                                let records = [];
                                let cards = Array.from(document.querySelectorAll('div[id*="destinationsAccordion"], div[data-testid*="destinationsAccordion"]'));
                                
                                cards.forEach(card => {
                                    let text = card.innerText || "";
                                    let flightMatch = text.match(/QP\\s*(\\d{3,4})/i);
                                    if (!flightMatch) return;
                                    
                                    let flightNo = "QP-" + flightMatch[1];
                                    let timeMatches = text.match(/\\b\\d{2}:\\d{2}\\b/g) || [];
                                    let depTime = timeMatches.length > 0 ? timeMatches[0] : "";
                                    
                                    let priceMatches = text.match(/[₹|Rs]\\s*([\\d,]+)/g) || [];
                                    let cleanPrices = priceMatches.map(p => parseInt(p.replace(/[^0-9]/g, ''))).filter(p => p > 1500 && p < 75000);
                                    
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
                                blocks = re.split(r'(?=(?:QP\s*\d{3,4}))', body_text, flags=re.IGNORECASE)
                                for block in blocks:
                                    fl_match = re.search(r'QP\s*(\d{3,4})', block, re.IGNORECASE)
                                    if not fl_match:
                                        continue
                                    fl_no = f"QP-{fl_match.group(1)}"

                                    times = re.findall(r'\b\d{2}:\d{2}\b', block)
                                    dep_time = times[0] if times else ""

                                    prices = [int(re.sub(r'[^\d]', '', p)) for p in re.findall(r'[₹|Rs]\s*[\d,]+', block)]
                                    valid_prices = [p for p in prices if 1500 < p < 75000]

                                    if fl_no and dep_time and valid_prices:
                                        valid_flights.append({
                                            'flight_no': fl_no,
                                            'departure_time': dep_time,
                                            'fare': min(valid_prices),
                                            'raw_text': block[:350]
                                        })

                            # --- STRICT ROUTE CHECK BEFORE DEDUPLICATION & SAVING ---
                            matched_flights = [
                                r for r in valid_flights
                                if matches_strict_route(r.get('raw_text', ''), origin, dest)
                            ]
                            discarded = len(valid_flights) - len(matched_flights)
                            if discarded > 0:
                                print(f"🧹 Discarded {discarded} off-route record(s) not matching {origin}->{dest}.", flush=True)

                            unique = {}
                            for r in matched_flights:
                                key = f"{r['flight_no']}_{r['departure_time']}"
                                if key not in unique or r['fare'] < unique[key]['fare']:
                                    unique[key] = r
                            final_flights = list(unique.values())

                            # --- 1-TIME RELOAD FALLBACK ---
                            if final_flights:
                                break
                            elif extract_retry == 0:
                                print("⚠️ Zero valid flights extracted. Reloading page once to retry...", flush=True)
                                page.reload(wait_until="domcontentloaded", timeout=45000)
                                page.wait_for_timeout(6000)

                        if confirmed_empty:
                            break

                        if final_flights:
                            with sqlite3.connect('airfare_index.db', timeout=30) as conn:
                                ensure_raw_fares_table(conn)
                                conn.executemany('''
                                    INSERT INTO raw_fares (timestamp, airline, route, advance_window_days, base_fare, taxes_fees, total_fare, ota_source, departure_time, flight_no)
                                    VALUES (datetime('now', '+5 hours', '+30 minutes'), ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                ''', [(
                                    "Akasa Air",
                                    route,
                                    window,
                                    round(f['fare'] * 0.85, 2),
                                    round(f['fare'] * 0.15, 2),
                                    f['fare'],
                                    "Akasa Direct",
                                    f['departure_time'],
                                    f['flight_no']
                                ) for f in final_flights])
                                conn.commit()
                            print(f"✅ Saved {len(final_flights)} direct records (Attempt {attempt}).", flush=True)
                            break
                        else:
                            raise Exception("Zero valid flights extracted from card texts.")

                    except Exception as e:
                        print(f"⚠️ Akasa Attempt {attempt} failed: {e}", flush=True)
                        if attempt == 1:
                            time.sleep(4)

                if not is_last_slot:
                    time.sleep(2)

        context.close()
        print("\n🎉 Akasa Multi-Route Scraping Complete!", flush=True)


if __name__ == "__main__":
    run_akasa_scraper()
