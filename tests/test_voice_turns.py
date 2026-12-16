import asyncio
import hashlib
import json
from datetime import datetime, timedelta
from uuid import uuid4

import httpx
import pytest

from hypo_agent import voice
from hypo_agent.core import create_app
from hypo_agent.schema import (
    AgentError, Content, FileRef, Guide, Label, Place, PlaceTarget, RawEvent, SendContent, Sender, SendRequest, new_id,
)
from hypo_agent.store.journal_archive import archive_old_journal
from hypo_agent.voice_turn import VOICE_INSTRUCTION

TURNS = "/v1/voice/turns"
REQUEST = {"text": "客厅现在几点？", "device_id": "oh2p"}
AUTH = {"Authorization": "Bearer demo-console"}


def client_for(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://core")


async def make_app(demo_config, data_dir, adapter_mock):
    app = create_app(demo_config, data_dir)
    ctx = app.state.ctx
    await ctx.http.aclose()
    ctx.http = adapter_mock.client()
    return app


def parse_frame(frame):
    attrs = dict(line.split(": ", 1) for line in frame.strip().splitlines())
    assert attrs["id"] == attrs["event"]
    return attrs["event"], json.loads(attrs["data"])


async def post_turn(client, **kwargs):
    response = await client.post(TURNS, json={**REQUEST, **kwargs}, headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()


async def get_stream(client, turn, after=None):
    path = f"{TURNS}/{turn['turn_id']}/events"
    headers = AUTH if after is None else {**AUTH, "Last-Event-ID": after}
    response = await asyncio.wait_for(client.get(path, headers=headers), 2)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-accel-buffering"] == "no"
    return [parse_frame(frame) for frame in response.text.strip().split("\n\n") if frame]


@pytest.mark.asyncio
async def test_voice_auth_validation_and_openapi(tmp_path, demo_config, adapter_mock):
    app = await make_app(demo_config, tmp_path / "data", adapter_mock)
    async with app.router.lifespan_context(app), client_for(app) as client:
        for method, path in (("POST", TURNS), ("GET", f"{TURNS}/unknown"),
                             ("GET", f"{TURNS}/unknown/events")):
            kwargs = {"json": REQUEST} if method == "POST" else {}
            assert (await client.request(method, path, **kwargs)).status_code == 401
            assert (await client.request(method, path, headers={"Authorization": "Bearer invalid"},
                                         **kwargs)).status_code == 401
        for invalid in ({"text": "  "}, {"request_id": "invalid"}, {"device_id": "a:b"}):
            assert (await client.post(TURNS, headers=AUTH, json={**REQUEST, **invalid})).status_code == 400
        assert (await client.get(f"{TURNS}/unknown", headers=AUTH)).status_code == 404
        assert (await client.get(f"{TURNS}/unknown/events", headers=AUTH)).status_code == 404
        console = (await client.post("/v1/console/say", headers=AUTH, json={"text": "你好"})).json()
        assert (await client.get(f"{TURNS}/{console['evt_id']}", headers=AUTH)).status_code == 404
        accepted = await post_turn(client)
        bad_cursor = {**AUTH, "Last-Event-ID": "invalid"}
        assert (await client.get(f"{TURNS}/{accepted['turn_id']}/events", headers=bad_cursor)).status_code == 400
        openapi = (await client.get("/openapi.json")).json()
        assert openapi["security"] == [{"BearerAuth": []}]
        stream = openapi["paths"][f"{TURNS}/{{turn_id}}/events"]["get"]
        assert stream["responses"]["200"]["content"]["text/event-stream"]["schema"]["$ref"].endswith(
            "/VoiceTurnSnapshot")
        assert stream["responses"]["401"]


@pytest.mark.asyncio
async def test_immediate_owner_dispatch_idempotency_and_restart(tmp_path, demo_config, monkeypatch, adapter_mock):
    data_dir = tmp_path / "data"
    app = await make_app(demo_config, data_dir, adapter_mock)
    ctx = app.state.ctx
    processed = []
    submitted = {}
    process = ctx.switchboard.process
    submit = ctx.runtime.backend.submit
    ctx.store.guides.put(Guide(id="voice-short-rule", scopes=["place:console:voice:oh2p"],
        body="语音说明的详细例子。" * 30, confirmed_at=ctx.now(), version=1,
        parameters={"reply_rules": ["读出时间时先说小时，再说分钟。"]}))

    async def count_process(batch):
        processed.append(batch.id)
        await process(batch)

    async def unexpected_judge(*args, **kwargs):
        pytest.fail("Voice turn ran the normal judge")

    async def capture_submit(ref, delivery):
        submitted[delivery.trace_id] = delivery.facts
        await submit(ref, delivery)

    # Disable background admission and configure long windows. The route must
    # schedule its own already-closed batch, independently of the scheduler tick.
    monkeypatch.setattr(ctx.switchboard, "ready_batches", lambda: ([], None))
    monkeypatch.setattr(ctx.switchboard, "process", count_process)
    monkeypatch.setattr(ctx.judge, "judge_many", unexpected_judge)
    monkeypatch.setattr(ctx.judge, "judge", unexpected_judge)
    monkeypatch.setattr(ctx.runtime.backend, "submit", capture_submit)
    cfg = ctx.config.current.routing
    cfg.rhythm.batch_direct, cfg.rhythm.window_s, cfg.rhythm.cooldown_s = True, 10, 60
    cfg.rhythm.max_wait_s = 30
    cfg.quick_ack_text, cfg.quick_ack_delay_s = "收到", 60
    request_id = str(uuid4())

    async with app.router.lifespan_context(app), client_for(app) as client:
        first = await post_turn(client, request_id=request_id, conversation_hint="opaque")
        duplicates = await asyncio.gather(*(post_turn(client, request_id=request_id, text="重复传输")
                                            for _ in range(5)))
        assert first == {"turn_id": first["evt_id"], "evt_id": first["evt_id"],
                         "bat_id": first["bat_id"], "request_id": request_id, "status": "accepted"}
        assert duplicates == [first] * 5
        frames = await get_stream(client, first)
        second = await post_turn(client, text="刚才我说的是书房")
        assert second["request_id"] != request_id
        assert (await get_stream(client, second))[1][0] == "reply"
        assert processed == [first["bat_id"], second["bat_id"]]

        for turn in (first, second):
            batch = ctx.store.batches.require(turn["bat_id"])
            assert batch.event_ids == [turn["evt_id"]]
            assert batch.place_key == "console:voice:oh2p"
            assert batch.opened_at == batch.closed_at and batch.close_reason == "single"
            rhythm = ctx.switchboard.batch_detail(batch)["rhythm"]
            assert rhythm == {"window_s": 0, "max_wait_s": 0, "cooldown_s": 0, "max_size": 1,
                              "cooldown_applied": False}
            assert batch.tags.person.person_id == ctx.owner().id
            assert batch.tags.from_owner and batch.tags.to_assistant
            delivery, = ctx.store.deliveries.list(trace_id=batch.id)
            assert delivery.node_id == ctx.nodes.director().id
            assert delivery.facts["reply_instruction"] == VOICE_INSTRUCTION
            assert [event.id for event in delivery.events] == [turn["evt_id"]]
            head = submitted[batch.id]
            assert head["reply_instruction"] == VOICE_INSTRUCTION
            rule = next(row for row in head["layered_rules"] if row["id"] == "voice-short-rule")
            assert rule["hard_rules"] == ["读出时间时先说小时，再说分钟。"] and "body" not in rule
            calls = ctx.store.journal.list(trace_id=batch.id, action="tool_call")
            assert [entry.detail["tool_name"] for entry in calls] == ["outbox.send"]
            send, = ctx.store.sends.list(trace_id=batch.id)
            assert send.status == "sent" and send.verdict.decision == "allow"
            assert ctx.store.journal.list(trace_id=batch.id, module="E1", action="gate")
        stored = ctx.store.events.require(first["evt_id"])
        assert stored.content[0].text == REQUEST["text"]
        assert "conversation_hint" not in stored.payload
        value, = ctx.store.db.execute("SELECT value FROM meta WHERE key=?",
                                     (f"voice_hint:{stored.id}",)).fetchone()
        assert json.loads(value) == "opaque"
        assert [kind for kind, _ in frames] == ["accepted", "reply", "done"]
        assert frames[1][1] == frames[2][1]
        assert frames[1][1]["text"] == "收到。这是主任的演示答复。"
        assert (await client.get(f"{TURNS}/{first['turn_id']}", headers=AUTH)).json() == frames[1][1]

    restarted = await make_app(demo_config, data_dir, adapter_mock)
    async with restarted.router.lifespan_context(restarted), client_for(restarted) as client:
        assert await post_turn(client, request_id=request_id, device_id="retry") == first
        assert await get_stream(client, first) == frames
        assert await get_stream(client, first, "accepted") == frames[1:]
        assert await get_stream(client, first, "reply") == frames[2:]
        assert await get_stream(client, first, "done") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("rollback", [False, True])
async def test_post_waits_for_outer_writer_before_dispatch_and_response(
        tmp_path, demo_config, adapter_mock, monkeypatch, rollback):
    app = await make_app(demo_config, tmp_path / "data", adapter_mock)
    ctx = app.state.ctx
    entered = asyncio.Queue()
    opened, release = asyncio.Event(), asyncio.Event()
    processed = []
    accept = ctx.inbox.accept_voice_turn

    class Rollback(Exception):
        pass

    async def writer():
        try:
            with ctx.store.transaction():
                ctx.store.db.execute("INSERT INTO meta VALUES('voice_test:writer', 'written')")
                opened.set()
                await release.wait()
                if rollback:
                    raise Rollback
        except Rollback:
            pass

    async def track_accept(*args):
        entered.put_nowait(None)
        return await accept(*args)

    def assert_committed(evt_id, bat_id):
        with ctx.store.open_readonly() as db:
            assert db.execute("SELECT json_extract(data,'$.bat_id') FROM events WHERE id=?",
                              (evt_id,)).fetchone() == (bat_id,)
            assert db.execute("SELECT 1 FROM batches WHERE id=?", (bat_id,)).fetchone() == (1,)

    async def track_dispatch(batch):
        assert_committed(batch.event_ids[0], batch.id)
        processed.append(batch.id)

    monkeypatch.setattr(ctx.inbox, "accept_voice_turn", track_accept)
    monkeypatch.setattr(ctx.switchboard, "process", track_dispatch)
    monkeypatch.setattr(ctx.switchboard, "ready_batches", lambda: ([], None))
    first_id, other_id = str(uuid4()), str(uuid4())
    async with app.router.lifespan_context(app), client_for(app) as client:
        async def submit_and_check(request_id):
            turn = await post_turn(client, request_id=request_id)
            assert_committed(turn["turn_id"], turn["bat_id"])
            return turn

        writer_task = asyncio.create_task(writer())
        await asyncio.wait_for(opened.wait(), 1)
        posts = [asyncio.create_task(submit_and_check(key)) for key in (first_id, first_id, other_id)]
        try:
            for _ in posts:
                await asyncio.wait_for(entered.get(), 1)
            assert not any(post.done() for post in posts)
            assert not processed
        finally:
            release.set()
            await writer_task
            responses = await asyncio.wait_for(asyncio.gather(*posts), 2)

        first, duplicate, other = responses
        assert first == duplicate
        assert first["turn_id"] != other["turn_id"]
        assert await submit_and_check(first_id) == first
        assert await submit_and_check(other_id) == other
        assert sorted(processed) == sorted([first["bat_id"], other["bat_id"]])
        with ctx.store.open_readonly() as db:
            assert bool(db.execute("SELECT 1 FROM meta WHERE key='voice_test:writer'").fetchone()) is not rollback


def test_first_reply_query_uses_send_index(ctx):
    plan = ctx.store.db.execute("EXPLAIN QUERY PLAN " + voice.REPLIES_SQL,
                                ("bat_test", "console:voice:oh2p")).fetchall()
    journal_searches = [step for *_, step in plan if step.startswith(("SEARCH j ", "SCAN j "))]
    assert journal_searches, plan
    assert all(step.startswith("SEARCH j USING INDEX ix_journal_send") for step in journal_searches), plan


class Connection:
    async def is_disconnected(self):
        return False


async def send(ctx, delivery, snd_id, text=None, *, place=None, part=None, labels=()):
    content = [part if part else SendContent(type="text", text=text)]
    return await ctx.gate.submit(SendRequest(id=snd_id, trace_id=delivery.trace_id,
        dlv_id=delivery.id, from_node=delivery.node_id, kind="say",
        target=PlaceTarget(place=place or delivery.reply_place), content=content, extra_labels=list(labels),
        content_hash=hashlib.sha256(content[0].model_dump_json().encode()).hexdigest()))


@pytest.mark.asyncio
async def test_reply_uses_a4_notifier_and_filters_nonreplies(ctx, monkeypatch):
    # Hold the normal runtime before it can emit any replies. Gate and outbound
    # below use their real logic. A long fallback makes event-driven wakeup testable.
    async def queue_only(delivery):
        return delivery

    monkeypatch.setattr(ctx.runtime, "deliver", queue_only)
    monkeypatch.setattr(voice, "WAKE_FALLBACK_S", 30)
    event = await ctx.inbox.accept_voice_turn(REQUEST["text"], str(uuid4()), REQUEST["device_id"], None)
    await asyncio.wait_for(ctx.switchboard.tasks["console:voice:oh2p"], 1)
    other = await ctx.inbox.accept_voice_turn("我补充一下", str(uuid4()), REQUEST["device_id"], None)
    await asyncio.wait_for(ctx.switchboard.tasks["console:voice:oh2p"], 1)
    delivery, = ctx.store.deliveries.list(trace_id=event.bat_id)
    other_delivery, = ctx.store.deliveries.list(trace_id=other.bat_id)
    assert [item.id for item in other_delivery.events] == [other.id]
    stream = voice.turn_events(ctx, Connection(), event, 0)
    task = None
    try:
        assert parse_frame(await anext(stream))[0] == "accepted"
        task = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        ack = await send(ctx, delivery, "snd_ack_example", "只是一条确认")
        commentary = await send(ctx, delivery, "snd_commentary_example", "中间播报")
        unrelated = await send(ctx, other_delivery, new_id("snd"), "其他批")
        other_place = await send(ctx, delivery, new_id("snd"), "另一个设备", place="console:voice:other")
        attachment = tmp_file(ctx)
        file = await send(ctx, delivery, new_id("snd"), part=SendContent(type="file", file_id=attachment.id))
        assert all(item.status == "sent" for item in (ack, commentary, unrelated, other_place, file))
        blocked = await send(ctx, delivery, new_id("snd"), "受限内容", place="wechat:voice-test",
                             labels=[Label(info_class="money")])
        assert blocked.status == "blocked" and blocked.verdict.decision == "block"
        ctx.log(event.bat_id, "D4", "session_output", "仅有模型文本", detail={"text": "私有草稿"})
        assert voice.snapshot(ctx, event).status == "running"
        await asyncio.sleep(0)
        assert not task.done()
        result = await send(ctx, delivery, new_id("snd"), "可以播报的答复。")
        kind, data = parse_frame(await asyncio.wait_for(task, .5))
        assert kind == "reply" and data["text"] == "可以播报的答复。"
        assert data["snd_id"] == result.id and data["elapsed_ms"] >= 0
        assert parse_frame(await anext(stream)) == ("done", data)
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
        assert ctx.voice_waiters == {}
        await send(ctx, delivery, new_id("snd"), "后台处理之后的另一条答复。")
        assert voice.snapshot(ctx, event).model_dump(mode="json") == data
        # Archive older audit rows using the existing archive-time fallback.
        ctx.log("system", "H2", "error", "用于保留一条比 A4 更新的记录")
        archive_old_journal(ctx.store, now=ctx.now() + timedelta(days=2), retention_days=1, min_keep_rows=1)
        assert not ctx.store.journal.list(trace_id=event.bat_id, module="A4")
        assert voice.snapshot(ctx, event).model_dump(mode="json") == data
    finally:
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await stream.aclose()
        await ctx.switchboard.stop()


def tmp_file(ctx):
    path = ctx.store.path / "files" / "voice-fixture.txt"
    path.write_text("fixture")
    return ctx.store.files.put(FileRef(id=new_id("fil"), path=str(path), name=path.name,
        mime="text/plain", size=7, origin="test"))


@pytest.mark.asyncio
async def test_gate_dry_run_does_not_speak(tmp_path, demo_config, adapter_mock):
    app = await make_app(demo_config, tmp_path / "data", adapter_mock)
    ctx = app.state.ctx
    ctx.config.current.gate.dry_run = True
    async with app.router.lifespan_context(app), client_for(app) as client:
        turn = await post_turn(client)
        frames = await get_stream(client, turn)
        assert [kind for kind, _ in frames] == ["accepted", "failed", "done"]
        assert frames[1][1]["error"] == "no_reply" and frames[1][1]["text"] is None
        assert frames[2][1] == frames[1][1]
        terminal_at, = ctx.store.db.execute("SELECT value FROM meta WHERE key=?",
                                           (f"voice_terminal_at:{turn['bat_id']}",)).fetchone()
        received_at = ctx.store.events.require(turn["evt_id"]).received_at
        assert frames[1][1]["elapsed_ms"] == int(
            (datetime.fromisoformat(terminal_at) - received_at).total_seconds() * 1000)
        ctx.clock_offset_s += 10
        assert await get_stream(client, turn, "failed") == [("done", frames[1][1])]
        assert (await client.get(f"{TURNS}/{turn['turn_id']}", headers=AUTH)).json() == frames[1][1]
        send, = ctx.store.sends.list(trace_id=turn["bat_id"])
        assert send.status == "dry_run"
        assert ctx.store.journal.list(trace_id=turn["bat_id"], module="E5", action="gate")


@pytest.mark.asyncio
@pytest.mark.parametrize(("key", "place"), [("console:voice:key", "owner"), ("console:key", "voice:oh2p")])
async def test_adapter_ingress_cannot_submit_voice_marker(ctx, key, place):
    raw = RawEvent(dedup_key=key, occurred_at=ctx.now(), seen_from="assistant", from_self=False,
        place=Place(id=place, kind="direct", title="语音"), sender=Sender(account="console-owner", display_name="本人"),
        content=[Content(type="text", text="测试")])
    with pytest.raises(AgentError) as exc:
        await ctx.inbox.accept("console", [raw])
    assert exc.value.error.code == "forbidden"
    assert not ctx.store.events.list(dedup_key=key)
