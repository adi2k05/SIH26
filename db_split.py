import os
import sqlite3

SRC_DB = "dec_airfare_index.db"
DST_DB = "airfare_index.db"
MOVE_DATE = "2026-12-19"

COLS = (
    "timestamp, airline, route, advance_window_days, "
    "base_fare, taxes_fees, total_fare, ota_source, departure_time, flight_no"
)
PLACEHOLDERS = ", ".join(["?"] * 10)

for path in (SRC_DB, DST_DB):
    if not os.path.exists(path):
        raise FileNotFoundError(f"Database not found: {path}")

with sqlite3.connect(SRC_DB, timeout=30) as src_conn, sqlite3.connect(DST_DB, timeout=30) as dst_conn:
    src_cur = src_conn.cursor()
    dst_cur = dst_conn.cursor()

    # 1. Fetch 19 Dec rows from dec_airfare_index.db in chronological order
    src_cur.execute(
        f"""
        SELECT {COLS}
        FROM raw_fares
        WHERE date(timestamp) = ?
        ORDER BY timestamp ASC, id ASC
        """,
        (MOVE_DATE,),
    )
    dec19_rows = src_cur.fetchall()

    # 2. Fetch existing rows (e.g., 20 Dec) from airfare_index.db in chronological order
    dst_cur.execute(
        f"""
        SELECT {COLS}
        FROM raw_fares
        WHERE date(timestamp) != ? OR timestamp IS NULL
        ORDER BY timestamp ASC, id ASC
        """,
        (MOVE_DATE,),
    )
    existing_dst_rows = dst_cur.fetchall()

    dst_cur.execute("SELECT COUNT(*) FROM raw_fares WHERE date(timestamp) = ?", (MOVE_DATE,))
    already_in_dst = dst_cur.fetchone()[0]

    print(f"Source ({SRC_DB}) -> {MOVE_DATE}: {len(dec19_rows):,} rows to move")
    print(f"Target ({DST_DB}) -> existing non-{MOVE_DATE} rows (20 Dec): {len(existing_dst_rows):,} rows")
    if already_in_dst:
        print(f"⚠️  Target ({DST_DB}) already has {already_in_dst:,} rows for {MOVE_DATE} (will be replaced by source rows).")

    if not dec19_rows:
        print(f"No {MOVE_DATE} records found in {SRC_DB}. Nothing to do.")
        raise SystemExit(0)

    confirm = input("\nProceed with sequential merge into airfare_index.db and removal from dec_airfare_index.db? (y/n): ").strip().lower()
    if confirm != "y":
        print("Aborted. No changes were made.")
        raise SystemExit(0)

    # 3. Rebuild airfare_index.db sequentially: 19 Dec first, then 20 Dec
    dst_cur.execute("DELETE FROM raw_fares")
    try:
        dst_cur.execute("DELETE FROM sqlite_sequence WHERE name = 'raw_fares'")
    except sqlite3.OperationalError:
        pass

    dst_cur.executemany(f"INSERT INTO raw_fares ({COLS}) VALUES ({PLACEHOLDERS})", dec19_rows)
    dst_cur.executemany(f"INSERT INTO raw_fares ({COLS}) VALUES ({PLACEHOLDERS})", existing_dst_rows)
    dst_conn.commit()
    print(f"\n✅ Saved {len(dec19_rows):,} ({MOVE_DATE}) + {len(existing_dst_rows):,} (existing) rows sequentially to {DST_DB}.")

    # 4. Only now delete 19 Dec from dec_airfare_index.db
    src_cur.execute("DELETE FROM raw_fares WHERE date(timestamp) = ?", (MOVE_DATE,))
    src_conn.commit()
    print(f"🗑️  Removed {src_cur.rowcount:,} ({MOVE_DATE}) rows from {SRC_DB}.")

    # 5. Reclaim disk space in both DBs
    dst_conn.execute("VACUUM")
    src_conn.execute("VACUUM")
    print("🧹 VACUUM complete on both databases.")

    # 6. Verify final sequential order in airfare_index.db
    print(f"\n📊 Final {DST_DB} order check:")
    dst_cur.execute(
        """
        SELECT date(timestamp) AS dt, COUNT(*), MIN(id), MAX(id)
        FROM raw_fares
        GROUP BY date(timestamp)
        ORDER BY MIN(id) ASC
        """
    )
    for dt, cnt, min_id, max_id in dst_cur.fetchall():
        print(f"  - {dt}: {cnt:,} rows (id {min_id:,} -> {max_id:,})")
