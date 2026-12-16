import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/cutover_from_legacy.py"


def directory_snapshot(directory):
    result = {}
    for path in (directory, *directory.rglob("*")):
        stat = path.stat()
        result[path.relative_to(directory)] = (stat.st_mtime_ns, stat.st_size)
    return result


@pytest.mark.parametrize("keep_wal", [False, True])
def test_dry_run_checks_wal_database_without_touching_source(tmp_path, monkeypatch, keep_wal):
    source = tmp_path / "legacy"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    monkeypatch.setenv("TMPDIR", str(source))
    database = source / "core.db"
    with sqlite3.connect(database) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        conn.execute("CREATE TABLE sample (value TEXT)")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("INSERT INTO sample VALUES ('committed')")
        conn.execute("PRAGMA user_version=7")
    try:
        if keep_wal:
            assert (source / "core.db-wal").stat().st_size > 0
            assert (source / "core.db-shm").is_file()
        else:
            conn.close()
            assert sorted(path.name for path in source.iterdir()) == ["core.db"]
        before = directory_snapshot(source)

        result = subprocess.run([sys.executable, str(SCRIPT), "--legacy-data-dir", str(source),
                                 "--target-profile", str(target)], capture_output=True, text=True)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "OK (ok, user_version=7)" in result.stdout
        assert directory_snapshot(source) == before
        assert not list(target.iterdir())
    finally:
        conn.close()


def test_dry_run_rejects_corrupt_database_without_touching_source(tmp_path):
    source = tmp_path / "legacy"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "core.db").write_bytes(b"invalid SQLite fixture")
    before = directory_snapshot(source)

    result = subprocess.run([sys.executable, str(SCRIPT), "--legacy-data-dir", str(source),
                             "--target-profile", str(target)], capture_output=True, text=True)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "FAIL (file is not a database)" in result.stdout
    assert directory_snapshot(source) == before
    assert not list(target.iterdir())
