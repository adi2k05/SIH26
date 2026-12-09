import undetected_chromedriver as uc
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.common.action_chains import ActionChains
from datetime import datetime, timedelta, timezone
import sqlite3
import subprocess
import random
import time
import traceback
import sys
import os
import threading

IST = timezone(timedelta(hours=5, minutes=30))

# --- HOTFIX FOR WinError 6 (including Chrome.__del__ unraisable exceptions) ---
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

original_unraisablehook = sys.unraisablehook
def suppress_winerror6_unraisablehook(unraisable):
    if (
        unraisable.exc_type is not None
        and issubclass(unraisable.exc_type, OSError)
        and getattr(unraisable.exc_value, 'winerror', None) == 6
    ):
        return
    original_unraisablehook(unraisable)
sys.unraisablehook = suppress_winerror6_unraisablehook
# ------------------------------------------------------------------------------


def ensure_raw_fares_table(conn):
    conn.execute('''
        CREATE TABLE IF NOT EXISTS raw_fares (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            airline TEXT, route TEXT, advance_window_days INTEGER, base_fare REAL,
            taxes_fees REAL, total_fare REAL, ota_source TEXT, departure_time TEXT, flight_no TEXT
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


def dismiss_overlays(driver):
    try:
        driver.execute_script("""
            let modals = document.querySelectorAll('div[data-cy="outsideModal"], .imageSliderModal, .loginModal, .overlay, .commonModal__close');
            modals.forEach(m => m.remove());
            document.body.style.overflow = 'auto';
        """)
    except Exception:
        pass


def check_for_block(driver):
    try:
        body_text = driver.find_element(By.TAG_NAME, "body").text.lower()
        if "network problem" in body_text or "unable to connect to our systems" in body_text:
            return True
    except Exception:
        pass
    return False


def clear_browser_data(driver):
    try:
        driver.execute_cdp_cmd('Network.clearBrowserCookies', {})
        driver.execute_cdp_cmd('Network.clearBrowserCache', {})
        driver.execute_cdp_cmd('Storage.clearDataForOrigin', {
            "origin": "https://www.makemytrip.com",
            "storageTypes": "all"
        })
        print("🧹 CDP: Cleared poisoned browser session storage and Akamai cookies.", flush=True)
    except Exception:
        pass


def kill_stale_mmt_chrome(profile_folder_name="mmt_browser_profile"):
    """Kills ONLY Chrome processes locked onto mmt_browser_profile (safe for other parallel scrapers)."""
    if os.name != "nt":
        return
    try:
        ps_cmd = (
            f"Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
            f"Where-Object {{ $_.CommandLine -like '*{profile_folder_name}*' }} | "
            f"ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}"
        )
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
    except Exception:
        pass


def force_close_mmt_driver(driver):
    """Closes MMT's Chrome + chromedriver cleanly and force-kills only its PID tree if stuck."""
    if not driver:
        return

    browser_pid = getattr(driver, "browser_pid", None)
    service_pid = None
    try:
        if getattr(driver, "service", None) and getattr(driver.service, "process", None):
            service_pid = driver.service.process.pid
    except Exception:
        pass

    try:
        clear_browser_data(driver)
    except Exception:
        pass

    try:
        driver.quit()
    except Exception:
        pass

    # Give Chrome a brief moment to exit cleanly before force-killing only MMT's PID tree
    time.sleep(1.5)

    for pid in (browser_pid, service_pid):
        if not pid:
            continue
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                )
            else:
                os.kill(pid, 9)
        except Exception:
            pass


def launch_mmt_driver(user_data_dir):
    """Clears any stale MMT profile lock and launches a fresh uc.Chrome session."""
    kill_stale_mmt_chrome(os.path.basename(user_data_dir))
    time.sleep(1.0)

    options = uc.ChromeOptions()
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("--start-maximized")
    options.add_argument(f"--user-data-dir={user_data_dir}")
    options.add_argument("--disable-background-timer-throttling")
    options.add_argument("--disable-backgrounding-occluded-windows")
    options.add_argument("--disable-renderer-backgrounding")

    driver = uc.Chrome(options=options, use_subprocess=True)
    return driver, WebDriverWait(driver, 35)


def is_dead_session_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    dead_markers = (
        "invalid session id",
        "no such window",
        "chrome not reachable",
        "disconnected",
        "session deleted",
        "target window already closed",
    )
    return any(m in msg for m in dead_markers)


def perform_ui_warmup(driver, wait, origin, dest, target_date):
    print("Performing UI Warmup (Bypassing Network Block)...", flush=True)
    driver.get("https://www.makemytrip.com/")
    time.sleep(3)

    if check_for_block(driver):
        raise Exception("WAF Block (Network Problem) triggered on homepage warmup.")

    print("Checking for initial dynamic promo modal (up to 7s)...", flush=True)
    modal_start = time.time()
    while time.time() - modal_start < 7.0:
        try:
            close_btn = driver.find_element(By.CSS_SELECTOR, 'span[data-cy="closeModal"], .commonModal__close')
            if close_btn.is_displayed():
                try:
                    close_btn.click()
                except Exception:
                    driver.execute_script("arguments[0].click();", close_btn)
                print("✅ Modal closed.", flush=True)
                break
        except Exception:
            pass
        time.sleep(0.5)

    dismiss_overlays(driver)
    time.sleep(1)

    print("Selecting departure city...", flush=True)
    from_label = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, 'label[for="fromCity"]')))
    ActionChains(driver).move_to_element(from_label).click().perform()
    time.sleep(1.5)

    from_input = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, 'input.react-autosuggest__input')))
    from_input.send_keys(origin)
    time.sleep(2.5)

    if not driver.execute_script("let opt = document.querySelector('li[role=\"option\"]'); if(opt) { opt.click(); return true; } return false;"):
        raise Exception(f"No suggestions loaded for origin {origin}")
    time.sleep(1.5)

    print("Selecting destination city...", flush=True)
    try:
        to_input = driver.find_element(By.CSS_SELECTOR, 'input.react-autosuggest__input')
        if not to_input.is_displayed():
            raise Exception("Hidden")
    except Exception:
        to_label = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, 'label[for="toCity"]')))
        ActionChains(driver).move_to_element(to_label).click().perform()
        time.sleep(1.5)
        to_input = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, 'input.react-autosuggest__input')))

    to_input.send_keys(dest)
    time.sleep(2.5)

    if not driver.execute_script("let opt = document.querySelector('li[role=\"option\"]'); if(opt) { opt.click(); return true; } return false;"):
        raise Exception(f"No suggestions loaded for destination {dest}")
    time.sleep(1.5)

    target_month_short = target_date.strftime("%b")[:3]
    target_month_full = target_date.strftime("%B")
    target_day_zero = f"{target_date.day:02d}"
    target_year = str(target_date.year)

    print(f"Selecting date: {target_month_short} {target_day_zero}, {target_year}...", flush=True)

    js_click_date = f"""
        let cells = document.querySelectorAll('.DayPicker-Day');
        for (let c of cells) {{
            let aria = c.getAttribute('aria-label');
            if (aria) {{
                let parts = aria.split(' '); 
                if (parts.length >= 4) {{
                    let cMonth = parts[1].substring(0,3); 
                    let cDay = parts[2];
                    let cYear = parts[3];
                    
                    if (cMonth === '{target_month_short}' && cYear === '{target_year}') {{
                        if (cDay === '{target_day_zero}' || cDay === parseInt('{target_day_zero}').toString()) {{
                            if (c.getAttribute('aria-disabled') === 'true') return false;
                            
                            let inner = c.querySelector('.dateInnerCell') || c;
                            inner.click();
                            return true;
                        }}
                    }}
                }}
            }}
        }}
        return false;
    """

    js_navigate_calendar = f"""
        let targetTime = new Date('{target_month_full} 1, {target_year}').getTime();
        let captions = document.querySelectorAll('.DayPicker-Caption > div');
        
        if (captions.length > 0) {{
            let visibleStr = captions[0].innerText.replace(/[^a-zA-Z0-9 ]/g, '').trim();
            let visibleTime = new Date(visibleStr.replace(' ', ' 1, ')).getTime();
            
            if (!isNaN(visibleTime) && targetTime < visibleTime) {{
                let prevBtn = document.querySelector('span[aria-label="Previous Month"], .DayPicker-NavButton--prev');
                if (prevBtn && prevBtn.getAttribute('aria-disabled') !== 'true') {{
                    prevBtn.click();
                    return;
                }}
            }}
        }}
        
        let nextBtn = document.querySelector('span[aria-label="Next Month"], .DayPicker-NavButton--next'); 
        if (nextBtn) nextBtn.click();
    """

    if not driver.execute_script(js_click_date):
        try:
            departure_label = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, 'label[for="departure"]')))
            ActionChains(driver).move_to_element(departure_label).click().perform()
            time.sleep(1.5)
        except Exception:
            pass

        for _ in range(12):
            if driver.execute_script(js_click_date):
                break
            driver.execute_script(js_navigate_calendar)
            time.sleep(0.8)

    time.sleep(1.5)
    print("Submitting search...", flush=True)
    search_btn = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, 'button.widgetSearchBtn, a.widgetSearchBtn, p[data-cy="submit"] button, p[data-cy="submit"] a')))
    ActionChains(driver).move_to_element(search_btn).click().perform()


# --- NEW EXTRACTION HELPERS INCORPORATED FROM TEST SCRIPT ---
def apply_stop_filter(driver, target_stop):
    """
    Clears all active stop filters using MMT's new 'filterPill' DOM structure,
    then specifically clicks the target filter ('Non Stop' or '1 Stop')
    """
    driver.execute_script("""
        let clearBtns = Array.from(document.querySelectorAll('*')).filter(el => el.innerText === 'Clear All' && el.tagName !== 'SCRIPT' && el.children.length === 0);
        if (clearBtns.length > 0) {
            clearBtns[0].click();
        } else {
            let activePills = document.querySelectorAll('.filterPillActive');
            activePills.forEach(pill => {
                if (pill.innerText && (pill.innerText.includes('Non Stop') || pill.innerText.includes('1 Stop'))) {
                    pill.click();
                }
            });
        }
    """)
    time.sleep(2.5)

    driver.execute_script(f"""
        let pills = document.querySelectorAll('.filterPill');
        for (let pill of pills) {{
            if (pill.innerText && pill.innerText.includes('{target_stop}')) {{
                if (!pill.classList.contains('filterPillActive')) {{
                    pill.click();
                }}
                break;
            }}
        }}
    """)
    time.sleep(4)


def extract_flights_from_dom(driver, origin, dest):
    js_extract = f"""
        let results = [];
        let cards = document.querySelectorAll('.listingCard, .listingCardWrap, div[class*="listingCard"]');
        
        cards.forEach(card => {{
            let cardText = card.innerText || "";
            let lowerText = cardText.toLowerCase();
            let lines = cardText.split('\\n').map(l => l.trim()).filter(l => l.length > 0);
            
            let hasOrigin = lines.some(l => new RegExp("\\\\b{origin}\\\\b").test(l));
            let hasDest = lines.some(l => new RegExp("\\\\b{dest}\\\\b").test(l));
            if (!hasOrigin || !hasDest) return;
            
            if ('{dest}' === 'BOM' && lowerText.includes('navi mumbai') && !lowerText.includes('mumbai')) return;
            if ('{origin}' === 'DEL' && (lowerText.includes('ghaziabad') || lowerText.includes('hindon')) && !lowerText.includes('new delhi')) return;
            
            let priceLine = lines.find(l => (l.includes('₹') || l.includes('Rs')) && /\\d/.test(l));
            if (!priceLine) return;
            
            let priceMatch = priceLine.match(/[₹|Rs]\\s*([\\d,]+)/);
            if (!priceMatch) return;
            
            let cleanPrice = parseInt(priceMatch[1].replace(/,/g, ''));
            if (isNaN(cleanPrice) || cleanPrice < 1000) return;
            
            let flightNum = "";
            let airline = "Unknown";
            
            for (let i = 0; i < Math.min(10, lines.length); i++) {{
                if (/^[A-Z0-9]{{2}}[\\-\\s]?\\d{{3,4}}/i.test(lines[i])) {{
                    flightNum = lines[i].replace(/\\s+/, '-'); 
                    if (i > 0) airline = lines[i-1]; 
                    break;
                }}
            }}
            
            if (!flightNum) return;
            if (airline === "Unknown" && lines.length > 2) airline = lines[0];
            
            let depTimeNode = card.querySelector('.flightCard_time');
            let depTime = "Unknown";
            if (depTimeNode && /\\d{{2}}:\\d{{2}}/.test(depTimeNode.innerText)) {{
                depTime = depTimeNode.innerText.match(/\\b(\\d{{2}}:\\d{{2}})\\b/)[0];
            }} else {{
                let times = cardText.match(/\\b(\\d{{2}}:\\d{{2}})\\b/g) || [];
                if (times.length > 0) depTime = times[0];
            }}
            
            results.push({{ 
                airline: airline, 
                flight_number: flightNum, 
                departure_time: depTime, 
                total_fare: cleanPrice 
            }});
        }});
        return results;
    """

    extracted_dict = {}
    for scroll_attempt in range(25):
        current_flights = driver.execute_script(js_extract)
        for f in current_flights:
            uniq_key = f"{f['flight_number']}_{f['departure_time']}_{f['total_fare']}"
            extracted_dict[uniq_key] = f

        driver.execute_script("window.scrollBy(0, 900);")
        time.sleep(1.2)

        at_bottom = driver.execute_script("return Math.ceil(window.innerHeight + window.scrollY) >= document.body.scrollHeight;")
        if at_bottom:
            time.sleep(1.5)
            current_flights = driver.execute_script(js_extract)
            for f in current_flights:
                uniq_key = f"{f['flight_number']}_{f['departure_time']}_{f['total_fare']}"
                extracted_dict[uniq_key] = f
            break

    return list(extracted_dict.values())
# -----------------------------------------------------------------


def run_mmt_multi_scraper():
    advance_windows = [1, 7, 15, 30, 45]
    top_20_routes = [
        "DEL-BOM", "BOM-DEL", "DEL-BLR", "BLR-DEL",
        "BOM-BLR", "BLR-BOM", "DEL-HYD", "HYD-DEL",
        "DEL-CCU", "CCU-DEL", "DEL-GOI", "BOM-GOI",
        "DEL-MAA", "MAA-DEL", "BOM-MAA", "MAA-BOM",
        "BLR-HYD", "HYD-BLR", "DEL-AMD", "AMD-DEL"
    ]

    print("Launching MakeMyTrip Pipeline Scraper (Anti-WAF Persistent Profile Mode + Sequential Pill Extraction)...", flush=True)
    user_data_dir = os.path.join(os.getcwd(), "mmt_browser_profile")
    profile_name = os.path.basename(user_data_dir)

    for route_idx, route in enumerate(top_20_routes):
        origin, dest = route.split("-")
        is_last_route = (route_idx == len(top_20_routes) - 1)

        all_done = all(is_already_scraped(route, w, "MakeMyTrip") for w in advance_windows)
        if all_done:
            print(f"\n⏩ Route {route} completely skipped (already collected today). Moving immediately to next.", flush=True)
            continue

        print(f"\n==================================================", flush=True)
        print(f"🛫 STARTING ROUTE [{route_idx+1}/20]: {route}", flush=True)
        print(f"==================================================", flush=True)

        driver = None
        try:
            driver, wait = launch_mmt_driver(user_data_dir)

            session_warmed_up = False
            scraped_any_window = False

            for win_idx, window in enumerate(advance_windows):
                is_last_window = (win_idx == len(advance_windows) - 1)

                if is_already_scraped(route, window, "MakeMyTrip"):
                    print(f"⏩ MMT: {route} | T+{window} already collected today. Skipping.", flush=True)
                    continue

                scraped_any_window = True
                target_date = datetime.now(IST) + timedelta(days=window)
                url_date = target_date.strftime("%d/%m/%Y")

                print(f"\n--- MMT Scraping: {route} | T+{window} Days ({url_date}) ---", flush=True)

                success = False
                for attempt in range(1, 3):
                    try:
                        if not session_warmed_up:
                            perform_ui_warmup(driver, wait, origin, dest, target_date)
                            session_warmed_up = True
                        else:
                            direct_url = f"https://www.makemytrip.com/flight/search?itinerary={origin}-{dest}-{url_date}&tripType=O&paxType=A-1_C-0_I-0&intl=false&cabinClass=E&lang=eng"
                            driver.get(direct_url)
                            time.sleep(4)

                        if check_for_block(driver):
                            raise Exception("WAF Block (Network Problem) triggered on search URL.")

                        dismiss_overlays(driver)

                        flights = []
                        # --- RAPID RELOAD MECHANISM ---
                        for refresh_count in range(1, 5):
                            print(f"Waiting for flight cards to render (Try {refresh_count}/4)...", flush=True)
                            try:
                                WebDriverWait(driver, 15).until(EC.presence_of_element_located((By.CSS_SELECTOR, ".listingCard, .listingCardWrap, div[class*='listingCard']")))
                                time.sleep(2)

                                # --- NEW SEQUENTIAL FILTER EXTRACTION ---
                                print("🔄 Phase 1: Extracting Non-Stop flights via pills...", flush=True)
                                apply_stop_filter(driver, 'Non Stop')
                                non_stop_flights = extract_flights_from_dom(driver, origin, dest)
                                flights.extend(non_stop_flights)

                                driver.execute_script("window.scrollTo(0, 0);")
                                time.sleep(1)

                                print("🔄 Phase 2: Extracting 1-Stop flights via pills...", flush=True)
                                apply_stop_filter(driver, '1 Stop')
                                one_stop_flights = extract_flights_from_dom(driver, origin, dest)
                                flights.extend(one_stop_flights)
                                # ----------------------------------------

                                if flights:
                                    break
                                else:
                                    print("⚠️ Zero flights parsed on this render. Triggering rapid reload...", flush=True)
                                    driver.refresh()
                                    time.sleep(5)
                                    dismiss_overlays(driver)
                            except Exception as inner_e:
                                if is_dead_session_error(inner_e):
                                    raise
                                print("⚠️ Page timeout or extraction failure. Triggering rapid reload...", flush=True)
                                driver.refresh()
                                time.sleep(5)
                                dismiss_overlays(driver)

                        if not flights:
                            raise Exception("Zero valid flights extracted after 4 rapid reloads.")

                        # Save successful flights to DB
                        db_records = []
                        for f in flights:
                            base_fare = round(f['total_fare'] * 0.85, 2)
                            taxes = round(f['total_fare'] * 0.15, 2)
                            db_records.append((
                                f['airline'], route, window, base_fare, taxes,
                                f['total_fare'], "MakeMyTrip", f['departure_time'], f['flight_number']
                            ))

                        with sqlite3.connect('airfare_index.db', timeout=30) as conn:
                            ensure_raw_fares_table(conn)
                            conn.executemany('''
                                INSERT INTO raw_fares (timestamp, airline, route, advance_window_days, base_fare, taxes_fees, total_fare, ota_source, departure_time, flight_no)
                                VALUES (datetime('now', '+5 hours', '+30 minutes'), ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ''', db_records)
                            conn.commit()

                        print(f"✅ Saved {len(flights)} verified flights (Attempt {attempt}).", flush=True)
                        success = True
                        break

                    except Exception as e:
                        short_err = str(e).splitlines()[0] if str(e) else repr(e)
                        print(f"⚠️ Attempt {attempt} failed: {short_err}", flush=True)
                        session_warmed_up = False

                        if is_dead_session_error(e):
                            print("🔄 Dead Chrome session detected! Force-closing and relaunching fresh MMT browser...", flush=True)
                            force_close_mmt_driver(driver)
                            driver = None
                            kill_stale_mmt_chrome(profile_name)
                            if not (attempt == 2 and is_last_window):
                                time.sleep(3)
                                driver, wait = launch_mmt_driver(user_data_dir)
                            continue

                        if "Network Problem" in str(e) or "WAF Block" in str(e):
                            print("🛡️ WAF Firewall Block detected! Engaging CDP purge...", flush=True)
                            clear_browser_data(driver)
                            time.sleep(2)
                            break
                        if attempt == 1:
                            time.sleep(5)

                if success and not is_last_window:
                    jitter = random.uniform(5.0, 9.0)
                    print(f"⏳ Cooling down for {round(jitter, 1)}s...", flush=True)
                    time.sleep(jitter)

            if scraped_any_window and not is_last_route:
                route_jitter = random.uniform(12.0, 18.0)
                print(f"\n⏳ Route complete. Cooling down for {round(route_jitter, 1)}s before next route...", flush=True)
                time.sleep(route_jitter)

        except Exception as e:
            short_err = str(e).splitlines()[0] if str(e) else repr(e)
            print(f"❌ Route Scrape failed. Exception: {short_err}", flush=True)
            traceback.print_exc()
        finally:
            if driver:
                force_close_mmt_driver(driver)
                driver = None
            kill_stale_mmt_chrome(profile_name)
            time.sleep(1.5)  # Let Windows release mmt_browser_profile file locks

            if not is_last_route:
                safety_sleep = random.uniform(15.0, 25.0)
                print(f"🛡️ Anti-Bot Safety Rest: Pausing for {round(safety_sleep, 1)}s before launching next route session...", flush=True)
                time.sleep(safety_sleep)

    print("\n🎉 MakeMyTrip Batch Scraping Complete!", flush=True)


if __name__ == "__main__":
    run_mmt_multi_scraper()
    os._exit(0)