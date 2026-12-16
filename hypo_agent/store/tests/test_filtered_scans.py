from hypo_agent.schema import Batch, now
from hypo_agent.store import Store


def test_status_in_and_unlimited_scans_apply_filters_before_limits(tmp_path):
    store = Store(tmp_path)
    for index in range(8):
        store.batches.put(Batch(id=f"bat_{index}", place_key="internal", event_ids=[],
            opened_at=now(), status="done" if index < 3 else "closed" if index % 2 else "waiting_judge"))
    pending = store.batches.list(status_in=("closed", "waiting_judge"), limit=None)
    assert [batch.id for batch in pending] == [f"bat_{index}" for index in range(3, 8)]
    assert [batch.id for batch in store.batches.list(status_in=("closed", "waiting_judge"), limit=2, offset=2)] == ["bat_5", "bat_6"]
    assert store.batches.list(status_in=(), limit=None) == []
    store.close()
