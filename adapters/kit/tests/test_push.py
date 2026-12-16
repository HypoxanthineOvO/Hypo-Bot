import json
from datetime import timedelta
import httpx
import pytest
from adapters.kit import AdapterStore, EventPusher, health
from hypo_agent.schema import RawEvent, Place, Sender, Content, AgentError, now


def event(key):
    return RawEvent(dedup_key=key, occurred_at=now(), seen_from="assistant", from_self=False,
        place=Place(id="room", kind="group", title="测试群"),
        sender=Sender(account="test", display_name="测试"), content=[Content(type="text", text="消息")])


@pytest.mark.asyncio
async def test_push_resends_until_explicit_partial_acknowledgement(tmp_path):
    store = AdapterStore(tmp_path)
    first, second = event("sim_qq:one"), event("sim_qq:two")
    store.enqueue("sim_qq", first)
    store.enqueue("sim_qq", second)
    seen = []

    async def core(request):
        assert request.headers["Authorization"] == "Bearer test-token"
        seen.append(json.loads(request.content)["events"])
        if len(seen) == 1:
            raise httpx.ReadTimeout("确认丢失")
        return httpx.Response(200, json={"accepted": [seen[-1][0]["dedup_key"]]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(core)) as http:
        pusher = EventPusher(store, http, "http://core/")
        with pytest.raises(AgentError):
            await pusher.flush("sim_qq", "test-token")
        assert store.pending("sim_qq") == [first, second]
        store.close()
        store = AdapterStore(tmp_path)
        pusher = EventPusher(store, http, "http://core/")
        assert store.pending("sim_qq") == [first, second]
        await pusher.flush("sim_qq", "test-token")
        assert store.pending("sim_qq") == [second]
        await pusher.flush("sim_qq", "test-token")
        assert store.pending("sim_qq") == []
        assert [len(batch) for batch in seen] == [2, 2, 1]
        assert health(store, "sim_qq").last_received_at == second.occurred_at
    store.close()


@pytest.mark.asyncio
async def test_push_backoff_is_per_channel_and_resets_after_confirmation(tmp_path, monkeypatch):
    instant = 100.0
    monkeypatch.setattr("adapters.kit.push.monotonic", lambda: instant)
    monkeypatch.setattr("adapters.kit.push.uniform", lambda low, high: 1.0)
    store = AdapterStore(tmp_path)
    raw = event("sim_qq:one")
    store.enqueue("sim_qq", raw)
    store.enqueue("sim_tg", event("sim_tg:one"))
    posts = []
    fail = True

    def core(request):
        key = json.loads(request.content)["events"][0]["dedup_key"]
        posts.append(key)
        if key.startswith("sim_qq:") and fail:
            return httpx.Response(503)
        return httpx.Response(200, json={"accepted": [key]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(core)) as http:
        pusher = EventPusher(store, http, "http://core")
        for failures, delay in enumerate((2, 5, 15, 30, 60, 60), 1):
            with pytest.raises(AgentError):
                await pusher.flush("sim_qq", "test-token")
            assert pusher.consecutive_failures["sim_qq"] == failures
            assert pusher.next_allowed_at["sim_qq"] == instant + delay
            assert (await pusher.flush("sim_qq", "test-token")).accepted == []
            assert posts.count(raw.dedup_key) == failures
            assert store.pending("sim_qq") == [raw]
            if failures == 1:
                assert (await pusher.flush("sim_tg", "test-token")).accepted == ["sim_tg:one"]
            instant += delay
        fail = False
        assert (await pusher.flush("sim_qq", "test-token")).accepted == [raw.dedup_key]
        assert not store.pending("sim_qq")
        assert not pusher.consecutive_failures and not pusher.next_allowed_at
        store.enqueue("sim_qq", event("sim_qq:two"))
        fail = True
        with pytest.raises(AgentError):
            await pusher.flush("sim_qq", "test-token")
        assert pusher.next_allowed_at["sim_qq"] == instant + 2
    store.close()


@pytest.mark.asyncio
async def test_unknown_ack_does_not_advance_position(tmp_path):
    store = AdapterStore(tmp_path)
    raw = event("sim_qq:one")
    store.enqueue("sim_qq", raw)
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"accepted": ["sim_qq:other"]}))) as http:
        with pytest.raises(AgentError):
            await EventPusher(store, http, "http://core").flush("sim_qq", "test-token")
    assert store.pending("sim_qq") == [raw]
    store.close()


@pytest.mark.asyncio
async def test_push_sends_in_batches(tmp_path):
    store = AdapterStore(tmp_path)
    for i in range(5):
        store.enqueue("sim_qq", event(f"sim_qq:{i}"))
    sizes = []

    async def core(request):
        events = json.loads(request.content)["events"]
        sizes.append(len(events))
        return httpx.Response(200, json={"accepted": [e["dedup_key"] for e in events]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(core)) as http:
        result = await EventPusher(store, http, "http://core", batch_size=2).flush("sim_qq", "t")
    assert sizes == [2, 2, 1] and len(result.accepted) == 5
    assert store.pending("sim_qq") == []
    store.close()


@pytest.mark.asyncio
async def test_push_default_batch_is_100(tmp_path):
    store = AdapterStore(tmp_path)
    for i in range(150):
        store.enqueue("sim_qq", event(f"sim_qq:{i}"))
    sizes = []

    async def core(request):
        events = json.loads(request.content)["events"]
        sizes.append(len(events))
        return httpx.Response(200, json={"accepted": [e["dedup_key"] for e in events]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(core)) as http:
        await EventPusher(store, http, "http://core").flush("sim_qq", "t")
    assert sizes == [100, 50]
    store.close()


async def test_permanent_event_error_is_quarantined_and_next_events_reach_core(tmp_path):
    channel = "sim_qq"
    store = AdapterStore(tmp_path)
    keys = [f"{channel}:{item}" for item in ("first", "bad", "last", "next")]
    for key in keys:
        store.enqueue(channel, event(key))

    def core(request):
        received = [item["dedup_key"] for item in json.loads(request.content)["events"]]
        if keys[1] in received:
            return httpx.Response(400, json={"code": "invalid_request"})
        return httpx.Response(200, json={"accepted": received})

    async with httpx.AsyncClient(transport=httpx.MockTransport(core)) as http:
        result = await EventPusher(store, http, "http://core", batch_size=3).flush(channel, "fixture")
    assert result.accepted == [keys[0], keys[2], keys[3]]
    store.close()
    store = AdapterStore(tmp_path)
    assert not store.pending(channel)
    assert store.db.execute("SELECT dedup_key,http_status FROM rejected_events").fetchall() == [(keys[1], 400)]
    assert store.db.execute("SELECT accepted FROM pending WHERE dedup_key=?", (keys[1],)).fetchone() == (0,)
    store.close()


@pytest.mark.parametrize("status", [401, 429, 503])
async def test_channel_error_does_not_quarantine_events(tmp_path, status):
    store = AdapterStore(tmp_path)
    raw = event("sim_qq:first")
    store.enqueue("sim_qq", raw)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(status))) as http:
        with pytest.raises(AgentError):
            await EventPusher(store, http, "http://core").flush("sim_qq", "fixture")
    assert store.pending("sim_qq") == [raw]
    assert store.db.execute("SELECT COUNT(*) FROM rejected_events").fetchone() == (0,)
    store.close()


@pytest.mark.parametrize("status", [400, 403, 404, 422])
async def test_version_rejected_event_replays_after_ttl_and_restart(tmp_path, monkeypatch, caplog, status):
    from adapters.kit import push

    channel = "sim_qq"
    first, second = event("sim_qq:version"), event("sim_qq:bad")
    store = AdapterStore(tmp_path)
    store.enqueue(channel, first)
    store.enqueue(channel, second)
    posts = []
    upgraded = False
    codes = {403: "forbidden", 404: "not_found", 422: "invalid_request"}

    def core(request):
        keys = [row["dedup_key"] for row in json.loads(request.content)["events"]]
        posts.append(keys)
        if first.dedup_key in keys and not upgraded:
            if status == 400:
                return httpx.Response(400, json={"code": "invalid_request", "message": "参数不正确：body.events.0.kind"})
            return httpx.Response(status, json={"code": codes[status]})
        if second.dedup_key in keys:
            return httpx.Response(400, json={"code": "invalid_request"})
        return httpx.Response(200, json={"accepted": keys})

    caplog.set_level("INFO", logger=push.__name__)
    async with httpx.AsyncClient(transport=httpx.MockTransport(core)) as http:
        assert (await EventPusher(store, http, "http://core").flush(channel, "token")).accepted == []
        store.close()
        store = AdapterStore(tmp_path)
        pusher = EventPusher(store, http, "http://core")
        upgraded = True
        posts.clear()
        assert (await pusher.flush(channel, "token")).accepted == [] and not posts
        replay_at = now() + push.REJECTION_RETRY_DELAY + timedelta(seconds=1)
        monkeypatch.setattr(push, "now", lambda: replay_at)
        assert (await pusher.flush(channel, "token")).accepted == [first.dedup_key]
        assert posts == [[first.dedup_key]]
        assert "reason=version_rejection_ttl channel=sim_qq count=1" in caplog.text
    store.close()


def test_health_only_decodes_latest_send_for_requested_channel(tmp_path):
    from hypo_agent.schema import AdapterSend

    store = AdapterStore(tmp_path)
    try:
        store.db.execute("INSERT INTO sent VALUES ('tg', 'old', '{}', 'invalid history')")
        latest = store.send("tg", AdapterSend(snd_id="new", place_id="room", content=[]))
        store.db.execute("INSERT INTO sent VALUES ('qq', 'other', '{}', 'other channel')")
        assert health(store, "tg").last_sent_at == latest.at
    finally:
        store.close()
