import sqlite3
from contextlib import closing

DB_PATH = "airfare_index.db"
KEEP_DATE = "2027-01-01"

with closing(sqlite3.connect(DB_PATH, timeout=30)) as conn:
    c = conn.cursor()

    c.execute("SELECT COUNT(*) FROM raw_fares WHERE date(timestamp) = ?", (KEEP_DATE,))
    keep_count = c.fetchone()[0]

    c.execute(
        "SELECT COUNT(*) FROM raw_fares WHERE date(timestamp) != ? OR timestamp IS NULL",
        (KEEP_DATE,),
    )
    delete_count = c.fetchone()[0]

    print(f"Database: {DB_PATH}")
    print(f"  - Keeping ({KEEP_DATE}): {keep_count:,} rows")
    print(f"  - Deleting (all other dates): {delete_count:,} rows")

    if delete_count == 0:
        print("Nothing to delete.")
    else:
        confirm = input(f"\nDelete {delete_count:,} rows and keep only {KEEP_DATE}? (y/n): ").strip().lower()
        if confirm == "y":
            c.execute(
                "DELETE FROM raw_fares WHERE date(timestamp) != ? OR timestamp IS NULL",
                (KEEP_DATE,),
            )
            conn.commit()
            print(f"Deleted {c.rowcount:,} rows.")
            conn.execute("VACUUM")
            print("VACUUM complete (disk space reclaimed).")
        else:
            print("Aborted. No rows were deleted.")
