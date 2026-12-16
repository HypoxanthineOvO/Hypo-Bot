from contextlib import closing
import json
import sqlite3
import pytest
from hypo_agent.store import Store
from hypo_agent.schema import AgentError, Batch, Event, JournalEntry, Place, now, new_id


def test_atomic_state_and_journal(tmp_path):
    store = Store(tmp_path)
    assert store.db_path == tmp_path / "core.db"
    batch = Batch(id=new_id("bat"), place_key="internal", event_ids=[],
                  opened_at=now(), status="open")
    entry = JournalEntry(id=new_id("jr"), at=now(), trace_id=batch.id,
                         module="A3", action="accept", summary="收到一件事", config_version=1)
    with pytest.raises(RuntimeError):
        with store.transaction():
            store.batches.put(batch, entry)
            raise RuntimeError("模拟崩溃")
    assert store.batches.get(batch.id) is None
    assert not store.journal.list()
    store.batches.put(batch, entry)
    store.batches.put(batch, entry)
    assert len(store.batches.list()) == len(store.journal.list()) == 1
    assert store.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    store.close()


def test_db_path_pragmas_and_query_plans(tmp_path, monkeypatch):
    override = tmp_path / "sqlite" / "state.db"
    monkeypatch.setenv("HYPO_AGENT_DB_PATH", str(override))
    store = Store(tmp_path / "data")
    try:
        assert store.db_path == override and override.is_file()
        assert not (store.path / "core.db").exists()
        for name, value in {"synchronous": 1, "wal_autocheckpoint": 1000, "journal_size_limit": 67108864,
                            "cache_size": -65536,
                            "temp_store": 2, "busy_timeout": 5000}.items():
            assert store.db.execute(f"PRAGMA {name}").fetchone() == (value,)
        queries = [
            ("SELECT value FROM meta WHERE key GLOB ?", "runtime_close:*", "sqlite_autoindex_meta_1"),
            ("SELECT value FROM meta WHERE key GLOB ?", "followup:*", "sqlite_autoindex_meta_1"),
            ("SELECT value FROM meta WHERE key GLOB ?", "knowledge:kn_*", "sqlite_autoindex_meta_1"),
            ("SELECT key FROM meta WHERE value = '' AND key GLOB ?", "node_token:*", "sqlite_autoindex_meta_1"),
            ("SELECT data FROM batches WHERE json_extract(data,'$.place_key') = ? "
             "AND json_extract(data,'$.status') = 'closed'", "qq:group", "ix_batches_place_status"),
            ("SELECT data FROM journal WHERE json_extract(data,'$.refs.dlv_id') = ?", "dlv_test", "ix_journal_dlv"),
            ("SELECT data FROM sends WHERE json_extract(data,'$.dlv_id') = ?", "dlv_test", "ix_sends_dlv"),
        ]
        for sql, value, index in queries:
            plan = store.db.execute(f"EXPLAIN QUERY PLAN {sql}", (value,)).fetchall()
            assert any("SEARCH" in detail and index in detail for *_, detail in plan), plan
    finally:
        store.close()


def test_writer_locks_follow_the_resolved_database_and_release_on_failure(tmp_path, monkeypatch):
    database = tmp_path / "z-shared" / "state.db"
    alias = tmp_path / "alias"
    alias.symlink_to(database.parent, target_is_directory=True)
    monkeypatch.setenv("HYPO_AGENT_DB_PATH", str(alias / database.name))
    other = tmp_path / "a-other"
    with closing(Store(tmp_path / "first")) as first:
        assert first.db_path == database
        with pytest.raises(AgentError) as conflict:
            Store(other)
        assert conflict.value.error.code == "unavailable"
        # The losing writer acquired the earlier directory lock before reaching the shared DB lock.
        with closing(Store(other, db_path=other / "core.db")) as independent:
            assert independent.db_path == other / "core.db"
    with closing(Store(other)) as second:
        assert second.db_path == database


def test_override_conflicts_with_default_database_and_open_failure_releases_locks(tmp_path, monkeypatch):
    default_dir = tmp_path / "default"
    other = tmp_path / "other"
    monkeypatch.delenv("HYPO_AGENT_DB_PATH", raising=False)
    with closing(Store(default_dir)) as first:
        with pytest.raises(AgentError) as conflict:
            Store(other, db_path=first.db_path)
        assert conflict.value.error.code == "unavailable"

    def broken_open(self):
        self.db = sqlite3.connect(self.db_path)
        raise RuntimeError("fixture open failure")

    with monkeypatch.context() as patch:
        patch.setattr(Store, "_open", broken_open)
        with pytest.raises(RuntimeError, match="fixture open failure"):
            Store(other, db_path=default_dir / "core.db")
    with closing(Store(default_dir)), closing(Store(other)):
        pass


def test_short_reply_lookups_use_exact_indexed_suffixes_on_both_tables(tmp_path):
    database = tmp_path / "core.db"
    at = now()
    place = Place(id="group:history", title="Test group", kind="group")
    event = Event(id="evt_reply", kind="message", bat_id="bat_reply", dedup_key="qq:reply",
                  occurred_at=at, received_at=at, channel_id="qq", place=place)
    # Load old rows before Store opens the database and builds the indexes. The longer
    # receipts all share the same final digits as the short references below.
    with closing(sqlite3.connect(database)) as old_db, old_db:
        for table in ("events", "sends"):
            old_db.execute(f"CREATE TABLE {table}(id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        old_db.executemany("INSERT INTO events VALUES(?, ?)", (
            (f"evt_{i}", json.dumps({"channel_id": "qq", "place": {"id": place.id}, "kind": "message",
                                      "occurred_at": at.isoformat(), "dedup_key": f"qq:legacy:{i}:91234"}))
            for i in range(2000)))
        old_db.executemany("INSERT INTO sends VALUES(?, ?)", (
            (f"snd_{i}", json.dumps({"status": "sent", "target": {"place": "qq:group:history"},
                                      "channel_message_id": f"qq:legacy:{i}:91234"}))
            for i in range(2000)))

    with closing(Store(tmp_path)) as store:
        for ref in ("1", "12", "4", "34", "234", "1234", "2:4", "123456789"):
            reply = event.model_copy(update={"reply_to": ref})
            assert not store.reply_targets_assistant(reply)
            statements = []
            steps = 0

            def count_step():
                nonlocal steps
                steps += 1
                return 0

            store.db.set_trace_callback(statements.append)
            store.db.set_progress_handler(count_step, 1)
            try:
                assert not store.reply_targets_assistant(reply)
            finally:
                store.db.set_progress_handler(None, 0)
                store.db.set_trace_callback(None)
            suffix = f"_{len(ref) + 1}" if len(ref) < 5 else ""
            for statement_token, expected in (("ORDER BY julianday(json_extract", "ix_events_reply_suffix"),
                                              ("ORDER BY julianday(sent_at)", "ix_sends_receipt_tail")):
                statement, = (sql for sql in statements if statement_token in sql)
                plan = store.db.execute("EXPLAIN QUERY PLAN " + statement).fetchall()
                assert any("SEARCH" in detail and expected + suffix + " " in detail for *_, detail in plan), plan
            assert steps < 500, (ref, steps)

        for ref in ("4", "34", "234", "1234", "2:4"):
            reply = event.model_copy(update={"reply_to": ref})
            target = event.model_copy(update={"id": f"evt_target_{ref}", "dedup_key": f"qq:legacy:place:{ref}",
                                              "seen_from": "assistant", "from_self": True})
            store.events.put(target)
            assert store._short_reply_event(reply) == target
            assert store.reply_targets_assistant(reply)
            store.db.execute("INSERT INTO sends VALUES(?, ?)", ("snd_short", json.dumps({
                "status": "sent", "target": {"place": "qq:group:history"},
                "channel_message_id": f"qq:legacy:place:{ref}",
            })))
            assert store._legacy_reply_send_time(reply, "qq:group:history") == (None,)
            store.db.execute("DELETE FROM sends WHERE id = 'snd_short'")


def test_terminal_batch_meta_cleanup_is_scoped_and_atomic(tmp_path):
    store = Store(tmp_path)
    try:
        batch = Batch(id="bat_[x]*", place_key="internal", event_ids=[], opened_at=now(), status="closed")
        keys = [f"{prefix}:{batch.id}{suffix}" for prefix, suffix in (
            ("retry", ""), ("unjudged", ""), ("judge", ":B2"), ("judge_probes", ":B2"),
            ("judge_attempts", ":B2"), ("attempts", ":B2"))]
        retained = ["judge:bat_xxx:B2", f"judge:{batch.id}x:B2", f"rhythm:{batch.id}"]
        store.batches.put(batch)
        store.db.executemany("INSERT INTO meta VALUES(?, '1')", [(key,) for key in keys + retained])
        with pytest.raises(RuntimeError), store.transaction():
            store.batches.put(batch.model_copy(update={"status": "failed"}))
            raise RuntimeError("rollback")
        assert len(store.db.execute("SELECT key FROM meta").fetchall()) == len(keys + retained)
        store.batches.put(batch.model_copy(update={"status": "done"}))
        assert {key for key, in store.db.execute("SELECT key FROM meta")} == set(retained)
    finally:
        store.close()


def test_person_cache_tracks_repository_raw_sql_and_rollback(ctx):
    store = ctx.store
    owner = ctx.owner()
    account = owner.accounts[0]
    assert store.account_names()[account.account] == owner.name
    renamed = owner.model_copy(update={"name": "renamed"})
    with pytest.raises(RuntimeError), store.transaction():
        store.persons.put(renamed)
        assert store.person_by_account(account.channel_id, account.account).name == renamed.name
        raise RuntimeError("rollback")
    assert store.owner_person().name == owner.name
    with sqlite3.connect(store.db_path) as external:
        external.execute("UPDATE persons SET data = json_set(data,'$.name','external') WHERE id = ?", (owner.id,))
    assert store.account_names()[account.account] == "external"
    store.db.execute("BEGIN")
    store.db.execute("UPDATE persons SET data = json_set(data,'$.name','raw') WHERE id = ?", (owner.id,))
    assert store.owner_person().name == "raw"
    store.db.execute("ROLLBACK")
    store.db.execute("UPDATE persons SET data = json_set(data,'$.name','next') WHERE id = ?", (owner.id,))
    detached = store.owner_person()
    detached.name = "changed in memory"
    assert store.account_names()[account.account] == store.owner_person().name == "next"


@pytest.mark.parametrize("view", ["before", "after", "search"])
def test_timeline_page_only_hydrates_selected_events(tmp_path, monkeypatch, view):
    from datetime import timedelta
    with closing(Store(tmp_path)) as store:
        start = now()
        event = Event(id="evt_0", bat_id="bat_test", kind="message", dedup_key="qq:0",
            channel_id="qq", place=Place(id="history", kind="group", title="历史"), occurred_at=start, received_at=start)
        with store.transaction():
            store.db.executemany("""INSERT INTO events VALUES(?, json_set(?, '$.id', ?, '$.occurred_at',?,
                '$.dedup_key',?))""", ((f"evt_{i}", event.model_dump_json(), f"evt_{i}",
                (start + timedelta(microseconds=i)).isoformat(), f"qq:{i}") for i in reversed(range(5000))))
        hydrated = []
        validate = Event.model_validate_json
        def count(data):
            obj = validate(data)
            hydrated.append(obj.id)
            return obj
        monkeypatch.setattr(Event, "model_validate_json", count)
        queries = []
        store.db.set_trace_callback(queries.append)
        if view == "before":
            page = store.place_timeline_before("qq:history")
        elif view == "after":
            page = store.place_timeline_after("qq:history", anchor=event)
        else:
            page = store.search_timeline(place_key="qq:history", query="未登记")
            page.reverse()
        store.db.set_trace_callback(None)
        selects = [q for q in queries if q.lstrip().upper().startswith("SELECT")]
        print(f"5000 events, {view} page of 20: {len(selects)} SELECTs, {len(hydrated)} Event models")
        assert [row.evt_id for row in page] == [f"evt_{i}" for i in range(4980, 5000)]
        assert len(selects) < 15 and len(hydrated) == 20


def test_repository_put_rejects_in_place_invalid_mutation_before_commit(tmp_path):
    from pydantic import ValidationError
    from hypo_agent.schema import Person, PersonProfile

    with closing(Store(tmp_path)) as store:
        owner = store.persons.put(Person(id="ps_owner", name="本人", is_owner=True, profile=PersonProfile()))
        assert len(owner.profile.interaction_points) == 0
        owner.profile.interaction_points.extend(["a"] * 33)
        with pytest.raises(ValidationError):
            store.persons.put(owner)
        reloaded = store.persons.require(owner.id)
        assert reloaded.profile.interaction_points == []
