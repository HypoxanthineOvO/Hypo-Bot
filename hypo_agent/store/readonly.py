import sqlite3
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def open_readonly_db(db_path: Path, *, busy_timeout_ms: int = 5000, cache_kb: int = 16384):
    uri = Path(db_path).resolve().as_uri()
    conn = sqlite3.connect(f"{uri}?mode=ro", uri=True, check_same_thread=False)
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        conn.execute(f"PRAGMA cache_size={-int(cache_kb)}")
        yield conn
    finally:
        conn.close()
