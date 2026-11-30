"""Print `table|rows` for every app table of a SQLite file after an integrity check (used by the R2 scripts).

Litestream's own bookkeeping tables (_litestream_*) are left out: they only exist once it has run."""
import sqlite3
import sys

db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
status = db.execute("PRAGMA integrity_check").fetchone()[0]
if status != "ok":
    sys.exit(f"integrity check failed: {status}")
for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name NOT GLOB '_litestream_*' ORDER BY name"):
    print(f"{table}|{db.execute(f'SELECT count(*) FROM \"{table}\"').fetchone()[0]}")
