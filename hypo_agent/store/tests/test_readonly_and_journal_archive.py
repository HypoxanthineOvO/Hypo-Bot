import asyncio
import sqlite3
import stat
import threading
from contextlib import closing
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from hypo_agent import duty
from hypo_agent.schema import JournalEntry, SendRequest
from hypo_agent.store import Store
from hypo_agent.store.journal_archive import archive_old_journal, archive_old_journal_async


NOW = datetime(2026, 11, 29, 4, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
EMPTY = {"archived": 0, "deleted": 0, "files": []}


def put_journal(store, id_, at):
    return store.journal.put(JournalEntry(id=id_, at=at, trace_id="trace", module="G1",
                                         action="accept", summary="测试流水账", config_version=1))


async def test_store_readonly_reads_committed_wal_in_worker_and_refuses_writes(tmp_path):
    database = tmp_path / "db #1?.sqlite"
    with closing(Store(tmp_path, db_path=database)) as store:
        put_journal(store, "committed", NOW)
        assert database.with_name(database.name + "-wal").stat().st_size > 0
        with store.open_readonly() as db:
            assert db.execute("PRAGMA query_only").fetchone() == (1,)
            assert db.execute("PRAGMA busy_timeout").fetchone() == (5000,)
            assert db.execute("PRAGMA cache_size").fetchone() == (-16384,)
            for statement in ("CREATE TABLE forbidden (id TEXT)", "INSERT INTO journal VALUES ('x', '{}')"):
                with pytest.raises(sqlite3.OperationalError, match="readonly"):
                    db.execute(statement)
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            db.execute("SELECT 1")

        def read(db):
            return threading.get_ident(), db.execute("SELECT id FROM journal ORDER BY id").fetchall()

        with store.transaction():
            put_journal(store, "pending", NOW)
            reader, rows = await store.run_readonly(read)
            assert reader != threading.get_ident()
            assert rows == [("committed",)]
        _, rows = await store.run_readonly(read)
        assert rows == [("committed",), ("pending",)]


async def test_background_writer_keeps_loop_and_snapshots_responsive(ctx):
    store = ctx.store
    owner = ctx.owner()
    revision = store.cache_revision("persons")
    loop = asyncio.get_running_loop()
    committing = asyncio.Event()
    release = threading.Event()

    def write(writer):
        def trace(sql):
            if sql == "COMMIT":
                loop.call_soon_threadsafe(committing.set)
                release.wait(3)

        writer.db.set_trace_callback(trace)
        try:
            with writer.transaction():
                writer.persons.put(owner.model_copy(update={"name": "后台提交"}))
                with pytest.raises(ValueError, match="savepoint"), writer.transaction():
                    put_journal(writer, "nested-abort", NOW)
                    raise ValueError("savepoint")
                for index in range(100):
                    put_journal(writer, f"worker-{index}", NOW)
        finally:
            writer.db.set_trace_callback(None)
        return threading.get_ident()

    def count(db):
        return db.execute("SELECT count(*) FROM journal WHERE id GLOB 'worker-*'").fetchone()[0]

    task = asyncio.create_task(store.run_write(write))
    try:
        await asyncio.wait_for(committing.wait(), 2)
        idle = asyncio.create_task(store.wait_for_write_idle())
        queued = asyncio.create_task(store.run_write(lambda _: threading.get_ident()))
        with store.open_readonly() as snapshot:
            snapshot.execute("BEGIN")
            assert count(snapshot) == 0
            assert await asyncio.gather(*(store.run_readonly(count) for _ in range(5))) == [0] * 5
            assert store.cache_revision("persons") == revision
            assert store.owner_person().name == owner.name
            assert not task.done() and not idle.done() and not queued.done()
            release.set()
            worker_id, queued_id, _ = await asyncio.gather(task, queued, idle)
            assert worker_id == queued_id != threading.get_ident()
            assert count(snapshot) == 0
    finally:
        release.set()
        await task

    assert await store.run_readonly(count) == 100
    assert store.journal.get("nested-abort") is None
    assert store.cache_revision("persons") != revision
    assert store.owner_person().name == "后台提交"

    def rollback(writer):
        with writer.transaction():
            put_journal(writer, "outer-abort", NOW)
            raise ValueError("outer transaction")

    with pytest.raises(ValueError, match="outer transaction"):
        await store.run_write(rollback)
    assert store.journal.get("outer-abort") is None
    await store.run_write(put_journal, "after-abort", NOW)
    assert store.journal.get("after-abort") is not None


async def test_background_writer_waits_for_foreground_transaction(tmp_path):
    with closing(Store(tmp_path)) as store:
        with store.transaction():
            put_journal(store, "foreground", NOW)
            with pytest.raises(RuntimeError, match="calling task's transaction"):
                await store.run_write(put_journal, "would-deadlock", NOW)
            task = asyncio.create_task(store.run_write(lambda writer: writer.journal.require("foreground")))
            await asyncio.sleep(0)
            assert not task.done()
        assert (await task).id == "foreground"


async def test_async_archive_rotates_by_shanghai_iso_week_and_keeps_floor(tmp_path):
    with closing(Store(tmp_path / "core", db_path=tmp_path / "db" / "active.db")) as store:
        rows = [
            ("utc_sunday_in_shanghai_monday", datetime.fromisoformat("2026-11-01T16:30:00+00:00")),
            ("recent", NOW - timedelta(days=1)),
            ("week46", NOW - timedelta(days=18)),
            ("week45", NOW - timedelta(days=23)),
            ("at_cutoff", NOW - timedelta(days=3)),
            ("old_but_at_floor", NOW - timedelta(days=25)),
            ("last", NOW),
        ]
        entries = {id_: put_journal(store, id_, at) for id_, at in rows}
        statements = []

        def trace_writer(writer):
            writer.db.set_trace_callback(lambda sql: statements.append((threading.get_ident(), sql)))

        await store.run_write(trace_writer)
        result = await archive_old_journal_async(store, now=NOW, min_keep_rows=2, chunk_size=2)
        directory = store.db_path.parent / "archives"
        week45, week46 = directory / "journal-2026-W45.db", directory / "journal-2026-W46.db"
        assert result == {"archived": 3, "deleted": 3, "files": [str(week45), str(week46)]}
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        for path, ids in ((week45, {"week45", "utc_sunday_in_shanghai_monday"}), (week46, {"week46"})):
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            with closing(sqlite3.connect(path)) as db:
                saved = {id_: JournalEntry.model_validate_json(data) for id_, data in db.execute("SELECT * FROM journal")}
                assert saved == {id_: entries[id_] for id_ in ids}
                assert {row[1] for row in db.execute("PRAGMA index_list(journal)")} >= {
                    "ix_journal_module_at", "ix_journal_trace_id",
                }
        assert {entry.id for entry in store.journal.list()} == {"recent", "at_cutoff", "old_but_at_floor", "last"}
        assert len(checkpoints := [tid for tid, sql in statements if sql == "PRAGMA wal_checkpoint(PASSIVE)"]) == 1
        assert checkpoints[0] != threading.get_ident()
        assert await archive_old_journal_async(store, now=NOW, min_keep_rows=2, chunk_size=2) == EMPTY


def test_sync_archive_verifies_every_file_in_a_chunk_before_deleting(tmp_path):
    directory = tmp_path / "weekly"
    directory.mkdir()
    previous = directory / "journal-2026-W46.db"
    with closing(Store(tmp_path / "core")) as store, closing(sqlite3.connect(previous)) as db:
        put_journal(store, "first", NOW - timedelta(days=23))
        second = put_journal(store, "second", NOW - timedelta(days=18))
        assert archive_old_journal(store, now=NOW, min_keep_rows=3, archive_dir=directory) == EMPTY
        db.execute("CREATE TABLE journal(id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        db.execute("INSERT INTO journal VALUES ('second', '{}')")
        db.commit()

        with pytest.raises(RuntimeError, match="journal archive verification failed: journal-2026-W46.db"):
            archive_old_journal(store, now=NOW, min_keep_rows=0, archive_dir=directory)
        assert {entry.id for entry in store.journal.list()} == {"first", "second"}

        db.execute("UPDATE journal SET data = ? WHERE id = 'second'", (second.model_dump_json(),))
        db.commit()
        result = archive_old_journal(store, now=NOW, min_keep_rows=0, archive_dir=directory)
        assert result == {"archived": 2, "deleted": 2, "files": [str(directory / "journal-2026-W45.db"), str(previous)]}
        assert store.journal.list() == []


@pytest.mark.parametrize("async_archive", [False, True])
@pytest.mark.parametrize("alias", ["direct", "symlink", "hardlink"])
async def test_archive_rejects_live_database_target_before_writing_any_chunk(tmp_path, async_archive, alias):
    target = tmp_path / "journal-2026-W45.db"
    database = target if alias == "direct" else tmp_path / "active.db"
    with closing(Store(tmp_path / "core", db_path=database)) as store:
        if alias == "symlink":
            target.symlink_to(database)
        elif alias == "hardlink":
            target.hardlink_to(database)
        entries = [
            put_journal(store, "safe_week_first", NOW - timedelta(days=18)),
            put_journal(store, "conflicting_week_later", NOW - timedelta(days=23)),
            put_journal(store, "recent", NOW),
        ]
        kwargs = dict(now=NOW, min_keep_rows=0, chunk_size=1, archive_dir=tmp_path)
        with pytest.raises(RuntimeError, match="journal archive target resolves to the active database") as exc:
            if async_archive:
                await archive_old_journal_async(store, **kwargs)
            else:
                archive_old_journal(store, **kwargs)

        assert str(exc.value) == f"journal archive target resolves to the active database: {target}"
        assert store.journal.list() == entries
        assert not (tmp_path / "journal-2026-W46.db").exists()


async def test_async_archive_preserves_latest_a4_and_e4_send_timestamps(tmp_path):
    with closing(Store(tmp_path)) as store:
        for snd_id in ("send-a4", "send-e4"):
            store.sends.put(SendRequest(
                id=snd_id, trace_id="trace", from_node="core", kind="say", target={"place": "tg:chat"},
                content=[{"type": "text", "text": "已发送"}], content_hash=snd_id, status="sent",
                channel_message_id=snd_id,
            ))
        a4_time = NOW - timedelta(days=20)
        e4_time = a4_time + timedelta(minutes=3)
        send_rows = [
            ("older-a4", "send-a4", "A4", "ok", a4_time - timedelta(minutes=1)),
            ("a4", "send-a4", "A4", "ok", a4_time),
            ("failed-a4", "send-a4", "A4", "failed", a4_time + timedelta(minutes=1)),
            ("e4", "send-e4", "E4", "ok", e4_time),
        ]
        for entry_id, snd_id, module, outcome, at in send_rows:
            store.journal.put(JournalEntry(id=entry_id, at=at, trace_id="trace", module=module,
                                           action="send", outcome=outcome, summary="发送记录", config_version=1,
                                           refs={"snd_id": snd_id}))
        recent = [put_journal(store, f"recent-{index}", NOW) for index in range(5)]
        timeline_query = {"place_key": "tg:chat", "since": a4_time, "before": NOW}
        expected_times = {"send-a4": a4_time, "send-e4": e4_time}
        assert {item.snd_id: item.at for item in store.search_timeline(**timeline_query)} == expected_times

        result = await archive_old_journal_async(store, now=NOW, min_keep_rows=5, chunk_size=1)

        assert result["archived"] == result["deleted"] == len(send_rows)
        assert store.journal.list() == recent
        assert store.db.execute("SELECT key, value FROM meta WHERE key GLOB 'send_time_*' ORDER BY key").fetchall() == [
            ("send_time_a4:send-a4", a4_time.isoformat()),
            ("send_time_e4:send-e4", e4_time.isoformat()),
        ]
        assert {item.snd_id: item.at for item in store.search_timeline(**timeline_query)} == expected_times


async def test_duty_archives_at_0430_once_per_day_without_timer_event(ctx, monkeypatch):
    clock = [NOW - timedelta(minutes=1)]
    monkeypatch.setattr(ctx, "now", lambda: clock[0])
    ctx.config.current.schedule.items = []
    store = ctx.store
    put_journal(store, "old", NOW - timedelta(days=4))
    with store.transaction():
        for index in range(1000):
            put_journal(store, f"recent-{index}", NOW)

    calls = []

    async def archive(store, *, now):
        calls.append(now)
        return await archive_old_journal_async(store, now=now)

    monkeypatch.setattr(duty, "archive_old_journal_async", archive)
    await ctx.duty.run_once()
    assert calls == []
    assert store.journal.get("old") is not None
    clock[0] = NOW
    await ctx.duty.run_once()
    await ctx.duty.run_once()
    assert calls == [NOW]
    assert store.journal.get("old") is None
    assert store.db.execute("SELECT value FROM meta WHERE key='journal_archive:last_date'").fetchone() == ("2026-11-29",)
    archived, = store.journal.list(module="G1", action="archive_write")
    assert archived.detail["archived"] == archived.detail["deleted"] == 1
    assert [state.id for state in store.schedule_state.list()] == ["builtin:session_unload"]
    assert store.events.list(kind="timer") == []

    clock[0] += timedelta(days=1)
    await ctx.duty.run_once()
    assert calls == [NOW, NOW + timedelta(days=1)]
    assert store.journal.list(module="G1", action="archive_write") == [archived]


async def test_duty_archive_can_retry_after_failure_and_dispatch_outside_window(ctx, monkeypatch):
    clock = [NOW]
    monkeypatch.setattr(ctx, "now", lambda: clock[0])
    calls = []

    async def archive(store, *, now):
        calls.append(now)
        if len(calls) in (1, 3):
            raise OSError("test archive failure")
        return EMPTY

    monkeypatch.setattr(duty, "archive_old_journal_async", archive)
    await ctx.duty.run_once()
    assert ctx.store.db.execute("SELECT value FROM meta WHERE key='journal_archive:last_date'").fetchone() is None
    assert any(entry.detail == {"type": "journal_archive", "error": "OSError"}
               for entry in ctx.store.journal.list(module="G1", action="error"))
    await ctx.duty.run_once()
    assert ctx.store.db.execute("SELECT value FROM meta WHERE key='journal_archive:last_date'").fetchone() == ("2026-11-29",)

    clock[0] -= timedelta(minutes=1)
    event = await ctx.inbox.internal("timer", "manual:journal_archive", {"to": "core", "type": "journal_archive"})
    with pytest.raises(OSError, match="test archive failure"):
        await ctx.core_handlers["journal_archive"](event)
    failure, = ctx.store.journal.list(module="G1", action="error", trace_id=event.bat_id)
    assert failure.outcome == "failed"
    assert failure.detail == {"type": "journal_archive", "error": "OSError"}

    await ctx.core_handlers["journal_archive"](event)
    assert calls == [NOW, NOW, clock[0], clock[0]]
