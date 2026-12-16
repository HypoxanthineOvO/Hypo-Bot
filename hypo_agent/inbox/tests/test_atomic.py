import pytest
from fastapi import FastAPI
import httpx
from hypo_agent.core.app import install_errors
from hypo_agent.schema import AgentError
from test_inbox import raw


@pytest.mark.asyncio
async def test_assignment_failure_rolls_back_everything(ctx, monkeypatch):
    assign = ctx.switchboard.assign
    journal_before = ctx.store.journal.list()

    def fail_after_batch(event):
        assert ctx.store.depth > 0
        assign(event)
        raise RuntimeError("归批中断")

    monkeypatch.setattr(ctx.switchboard, "assign", fail_after_batch)
    with pytest.raises(RuntimeError):
        await ctx.inbox.accept("sim_qq", [raw(ctx)])
    assert ctx.store.events.list() == []
    assert ctx.store.batches.list() == []
    assert ctx.store.journal.list() == journal_before


@pytest.mark.asyncio
async def test_internal_payload_and_dedup(ctx):
    payload = {"to": "director", "type": "report", "answer": 42}
    event = await ctx.inbox.internal("system", "report:one", payload)
    assert event.payload == payload
    assert await ctx.inbox.internal("system", "report:one", payload) == event
    with pytest.raises(AgentError):
        await ctx.inbox.internal("system", "report:one", {**payload, "answer": 43})
    with pytest.raises(AgentError):
        await ctx.inbox.internal("system", "report:two", {"to": "director"})


async def test_onboarding_marker_rolls_back_with_the_incoming_message(ctx, monkeypatch):
    assign = ctx.switchboard.assign
    event = raw(ctx)

    def fail_checkin(note):
        if note.kind == "system":
            raise RuntimeError("请示归批中断")
        return assign(note)

    with monkeypatch.context() as patch:
        patch.setattr(ctx.switchboard, "assign", fail_checkin)
        with pytest.raises(RuntimeError, match="请示归批中断"):
            await ctx.inbox.accept("sim_qq", [event])
    assert not ctx.store.events.list()
    assert ctx.store.db.execute("SELECT 1 FROM meta WHERE key=?", ("group_onboarded:sim_qq:project-group",)).fetchone() is None
    await ctx.inbox.accept("sim_qq", [event])
    assert len(ctx.store.events.list(kind="system")) == 1


@pytest.mark.asyncio
async def test_channel_auth_and_namespace(ctx):
    app = FastAPI()
    install_errors(app)
    ctx.inbox.register(app)
    channels = {c.id: c for c in ctx.config.current.channels.channels}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://core") as client:
        body = {"events": [raw(ctx).model_dump(mode="json")]}
        path = "/v1/channels/sim_qq/events"
        assert (await client.post(path, json=body)).status_code == 401
        client.headers["Authorization"] = f"Bearer {channels['sim_tg'].token}"
        assert (await client.post(path, json=body)).status_code == 401
        client.headers["Authorization"] = f"Bearer {channels['sim_qq'].token}"
        assert (await client.post(path, json=body)).json() == {"accepted": ["sim_qq:one"]}
        assert (await client.post(path, json=body)).status_code == 200
        body["events"][0]["dedup_key"] = "sim_tg:spoof"
        assert (await client.post(path, json=body)).status_code == 403
    assert len(ctx.store.events.list(kind="message")) == 1


@pytest.mark.asyncio
async def test_owner_self_message_is_not_ignored(ctx):
    event = raw(ctx, "sim_wechat_owner:self", from_self=True)
    event.seen_from = "owner"
    accepted = (await ctx.inbox.accept("sim_wechat_owner", [event]))[0]
    assert accepted.disposition == "accepted"
