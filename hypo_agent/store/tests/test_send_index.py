from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import sqlite3

import pytest

from hypo_agent.schema import SendRequest
from hypo_agent.store import Store


def test_send_index_backfills_and_tracks_changes_across_connections(tmp_path):
    now = datetime.now(timezone.utc)
    early = now - timedelta(days=10)
    send = SendRequest(id="snd_old", trace_id="trace", dlv_id="dlv_old", from_node="node", kind="say",
                       target={"place": "tg:1"}, status="sent", content=[], content_hash="test")
    with closing(sqlite3.connect(tmp_path / "core.db")) as db:
        db.execute("CREATE TABLE sends(id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        db.execute("INSERT INTO sends VALUES (?,?)", (send.id, send.model_dump_json()))
        db.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("INSERT INTO meta VALUES ('send_time_e4:snd_old',?)", (early.isoformat(),))
        db.commit()

    with closing(Store(tmp_path)) as store:
        assert store._timeline_sends(places={"tg:1"})[0].at == early
        assert not store._timeline_sends(since=now)
        with pytest.raises(RuntimeError), store.transaction():
            store.set_send_route(send.id, "tg:2")
            store.db.execute("INSERT INTO meta VALUES ('outbound_topic:snd_old',?)",
                             (json.dumps({"topic": "007", "place_key": "tg:2"}),))
            assert store._timeline_sends(places={"tg:2:7"})[0].snd_id == send.id
            raise RuntimeError
        assert store._timeline_sends(places={"tg:1"})[0].snd_id == send.id
        with closing(sqlite3.connect(store.db_path)) as db:
            entry = dict(module="A4", action="send", outcome="ok", at=now.isoformat(), refs={"snd_id": send.id})
            db.execute("INSERT INTO journal VALUES ('confirmed',?)", (json.dumps(entry),))
            db.commit()
        assert store._timeline_sends(since=now)[0].at == now
        store.sends.put(send.model_copy(update={"status": "unknown"}))
        assert not store._timeline_sends()
        assert store._timeline_sends(statuses=("unknown",))[0].at == now


async def test_journal_worker_does_not_expire_person_directory(ctx):
    directory = ctx.store._person_directory()
    entry = ctx.entry("test", "G1", "accept", "测试")
    await ctx.store.run_write(lambda writer: writer.journal.put(entry))
    assert ctx.store._person_directory() is directory
