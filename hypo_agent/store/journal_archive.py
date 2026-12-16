import asyncio
import json
import os
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from functools import partial
from itertools import batched
from pathlib import Path
from hypo_agent.timezones import get_timezone


SQL_BATCH_SIZE = 500
DEFAULT_RETENTION_DAYS = 3
ARCHIVE_DDL = """
CREATE TABLE IF NOT EXISTS journal(id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_journal_module_at ON journal(
    json_extract(data,'$.module'), json_extract(data,'$.at'));
CREATE INDEX IF NOT EXISTS ix_journal_trace_id ON journal(json_extract(data,'$.trace_id'));
"""


def _archive_selection(db, *, now, retention_days, min_keep_rows, chunk_size, directory, source_db_path):
    if retention_days < 1 or min_keep_rows < 0 or chunk_size < 1:
        raise ValueError("retention_days and chunk_size must be positive, min_keep_rows must be non-negative")

    cutoff_iso = (now - timedelta(days=retention_days)).isoformat()
    conditions = ["julianday(json_extract(data,'$.at')) < julianday(?)"]
    params = [cutoff_iso]
    if min_keep_rows:
        row = db.execute(
            "SELECT rowid FROM journal ORDER BY rowid DESC LIMIT 1 OFFSET ?", (min_keep_rows - 1,),
        ).fetchone()
        if row is None:
            return None
        conditions.append("rowid < ?")
        params.append(row[0])
    where = " AND ".join(conditions)
    # Preflight all eligible weeks if an active DB alias is present, even if a later chunk would reach it.
    aliases = {path.name: path for path in _active_archive_targets(directory.glob("journal-*.db"), source_db_path)}
    if aliases:
        for (at,) in db.execute(f"SELECT json_extract(data,'$.at') FROM journal WHERE {where}", params):
            if (path := aliases.get(_archive_filename(at, now.tzinfo))) is not None:
                raise RuntimeError(f"journal archive target resolves to the active database: {path}")
    params.append(chunk_size)
    return f"SELECT rowid, id, data, json_extract(data,'$.at') FROM journal WHERE {where} ORDER BY rowid LIMIT ?", params


def _archive_filename(at, zone=None):
    try:
        timestamp = datetime.fromisoformat(at)
    except (TypeError, ValueError):
        return "journal-unknown.db"
    if timestamp.tzinfo is None:
        # SQLite's julianday also reads timestamps without a zone as UTC.
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    year, week, _ = timestamp.astimezone(zone or get_timezone()).isocalendar()
    return f"journal-{year}-W{week:02d}.db"


def _active_archive_targets(paths, source_db_path):
    source_resolved = Path(source_db_path).resolve()
    source_stat = os.stat(source_resolved)
    for path in paths:
        if path.resolve() == source_resolved:
            yield path
            continue
        try:
            target_stat = os.stat(path)
        except FileNotFoundError:
            continue
        if os.path.samestat(target_stat, source_stat):
            yield path


def _write_archives(directory, rows, *, source_db_path, zone):
    groups = defaultdict(dict)
    for _, id_, data, at in rows:
        groups[directory / _archive_filename(at, zone)][id_] = data
    if (path := next(_active_archive_targets(groups, source_db_path), None)) is not None:
        raise RuntimeError(f"journal archive target resolves to the active database: {path}")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)

    files = set()
    for path, entries in groups.items():
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with closing(sqlite3.connect(path)) as db:
            db.executescript(ARCHIVE_DDL)
            db.executemany("INSERT OR IGNORE INTO journal(id, data) VALUES (?, ?)", entries.items())
            db.commit()
            for ids in batched(entries, SQL_BATCH_SIZE):
                placeholders = ",".join("?" for _ in ids)
                saved = dict(db.execute(f"SELECT id, data FROM journal WHERE id IN ({placeholders})", ids))
                if saved != {id_: entries[id_] for id_ in ids}:
                    raise RuntimeError(f"journal archive verification failed: {path.name}")
        files.add(str(path))
    return files


def _delete_archived_rows(store, rows):
    send_times = {}
    # Selection is in rowid order, matching the timeline's newest-entry lookup.
    for _, _, data, at in rows:
        entry = json.loads(data)
        refs = entry.get("refs") or {}
        snd_id = refs.get("snd_id") if isinstance(refs, dict) else None
        timestamp = entry.get("at") or at
        if not snd_id or not timestamp:
            continue
        if entry.get("module") == "A4" and entry.get("action") == "send" and entry.get("outcome") == "ok":
            send_times[f"send_time_a4:{snd_id}"] = timestamp
        elif entry.get("module") == "E4":
            send_times[f"send_time_e4:{snd_id}"] = timestamp

    deleted = 0
    with store.transaction():
        store.db.executemany("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", send_times.items())
        for ids in batched((row[1] for row in rows), SQL_BATCH_SIZE):
            placeholders = ",".join("?" for _ in ids)
            deleted += store.db.execute(f"DELETE FROM journal WHERE id IN ({placeholders})", ids).rowcount
    return deleted


def _checkpoint(store):
    if not store.db.in_transaction:
        # A concurrent reader may still need older WAL frames.
        store.db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()


def archive_old_journal(
    store, *, now: datetime, retention_days: int = DEFAULT_RETENTION_DAYS, min_keep_rows: int = 1000,
    chunk_size: int = 1000, archive_dir: Path | None = None,
) -> dict:
    directory = Path(archive_dir) if archive_dir is not None else store.db_path.parent / "archives"
    selection = _archive_selection(
        store.db, now=now, retention_days=retention_days, min_keep_rows=min_keep_rows, chunk_size=chunk_size,
        directory=directory, source_db_path=store.db_path,
    )
    if selection is None:
        return {"archived": 0, "deleted": 0, "files": []}
    archived = deleted = 0
    files = set()
    while rows := store.db.execute(*selection).fetchall():
        files.update(_write_archives(directory, rows, source_db_path=store.db_path, zone=now.tzinfo))
        deleted += _delete_archived_rows(store, rows)
        archived += len(rows)
    if deleted:
        _checkpoint(store)
    return {"archived": archived, "deleted": deleted, "files": sorted(files)}


async def archive_old_journal_async(
    store, *, now: datetime, retention_days: int = DEFAULT_RETENTION_DAYS, min_keep_rows: int = 1000,
    chunk_size: int = 1000, archive_dir: Path | None = None,
) -> dict:
    directory = Path(archive_dir) if archive_dir is not None else store.db_path.parent / "archives"
    selection = await store.run_readonly(partial(
        _archive_selection, now=now, retention_days=retention_days, min_keep_rows=min_keep_rows, chunk_size=chunk_size,
        directory=directory, source_db_path=store.db_path,
    ))
    if selection is None:
        return {"archived": 0, "deleted": 0, "files": []}
    archived = deleted = 0
    files = set()

    def read_chunk(db):
        return db.execute(*selection).fetchall()

    while rows := await store.run_readonly(read_chunk):
        files.update(await asyncio.to_thread(_write_archives, directory, rows, source_db_path=store.db_path, zone=now.tzinfo))
        deleted += await store.run_write(_delete_archived_rows, rows)
        archived += len(rows)
    if deleted:
        await store.run_write(_checkpoint)
    return {"archived": archived, "deleted": deleted, "files": sorted(files)}
