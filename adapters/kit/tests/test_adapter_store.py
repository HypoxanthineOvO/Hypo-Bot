from datetime import timedelta
import sqlite3

import pytest
from adapters.kit import AdapterStore, health
from hypo_agent.schema import AdapterSend, SendContent, AgentError, Place, RawEvent, Sender, now


def test_send_idempotency_survives_restart(tmp_path):
    request = AdapterSend(snd_id="snd_test", place_id="group", content=[SendContent(type="text", text="你好")])
    store = AdapterStore(tmp_path)
    first = store.send("sim_qq", request)
    assert store.send("sim_qq", request) == first
    store.close()
    store = AdapterStore(tmp_path)
    assert store.status("sim_qq", request.snd_id).state == "sent"
    assert store.send("sim_qq", request) == first
    assert len(store.outbox("sim_qq")) == 1
    with pytest.raises(AgentError):
        store.send("sim_qq", request.model_copy(update={"place_id": "other"}))
    store.close()


def test_acknowledged_pending_retention_preserves_unacked_events_and_latest_time(tmp_path):
    old = now() - timedelta(days=30)
    stamp = now()

    def event(key, at):
        return RawEvent(dedup_key=key, occurred_at=at, seen_from="assistant", from_self=False,
                        place=Place(id="place", kind="direct", title="私聊"),
                        sender=Sender(account="peer", display_name="对方"), content=[])

    with sqlite3.connect(tmp_path / "adapter.db") as db:
        db.execute("""CREATE TABLE pending(channel TEXT, dedup_key TEXT, event TEXT, accepted INTEGER DEFAULT 0,
                      PRIMARY KEY(channel, dedup_key))""")
        rows = [("wechat", "expired", old, 1), ("wechat", "unacked", old, 0), ("wechat", "current", stamp, 1),
                ("qq", "last-seen", old, 1)]
        db.executemany("INSERT INTO pending VALUES(?,?,?,?)",
                       [(channel, key, event(key, at).model_dump_json(), ack) for channel, key, at, ack in rows])

    store = AdapterStore(tmp_path)
    try:
        assert [row.dedup_key for row in store.pending("wechat")] == ["unacked"]
        assert store.db.execute("SELECT dedup_key FROM pending ORDER BY rowid").fetchall() == [
            ("unacked",), ("current",), ("last-seen",),
        ]
        assert health(store, "wechat").last_received_at == stamp
        assert health(store, "qq").last_received_at == old
        store.acknowledge("wechat", ["unacked"])
        store._next_pending_cleanup = 0
        assert not store.pending("wechat")
        assert store.db.execute("SELECT accepted_at FROM pending WHERE dedup_key='unacked'").fetchone()[0]
    finally:
        store.close()
