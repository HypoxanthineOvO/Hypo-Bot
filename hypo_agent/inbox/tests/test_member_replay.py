from unittest.mock import AsyncMock
import pytest
from hypo_agent.schema import AgentError, RawContent
from test_members import joined, seed_legacy_member_restore


@pytest.mark.asyncio
async def test_legacy_member_answer_hook_is_idempotent(ctx):
    pending = await seed_legacy_member_restore(ctx)
    ask = await ctx.gate.answer(pending.id, "恢复", None, "console")
    assert ctx.store.places.require("sim_qq:project-group").audience_level == 2
    place = ctx.store.places.require("sim_qq:project-group")
    place.audience_level = 3
    ctx.store.places.put(place)
    await ctx.inbox.on_member_answer(ask)
    assert ctx.store.places.require(place.place_key).audience_level == 3


@pytest.mark.asyncio
async def test_member_event_with_message_content_is_rejected_atomically(ctx):
    incoming = joined(ctx)
    incoming.content = [RawContent(type="text", text="不能夹带消息")]
    with pytest.raises(AgentError):
        await ctx.inbox.accept("sim_qq", [incoming])
    assert ctx.store.events.list() == [] and ctx.store.asks.list() == []
    assert ctx.store.places.require("sim_qq:project-group").audience_level == 2


@pytest.mark.asyncio
async def test_mentions_owner_is_preserved_without_changing_event_kind(ctx):
    from test_inbox import raw
    incoming = raw(ctx)
    incoming.mentions_owner = True
    event = (await ctx.inbox.accept("sim_qq", [incoming]))[0]
    assert event.kind == "message" and event.mentions_owner
    assert (await ctx.inbox.accept("sim_qq", [incoming]))[0] == event


@pytest.mark.asyncio
async def test_member_batch_has_readable_internal_event_in_console(ctx, monkeypatch):
    import httpx
    from fastapi import FastAPI
    from hypo_agent.core.app import install_errors
    monkeypatch.setattr(ctx.gate, "send_ask_notice", AsyncMock())
    event = (await ctx.inbox.accept("sim_qq", [joined(ctx)]))[0]
    app = FastAPI()
    install_errors(app)
    ctx.console.register(app)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://core",
            headers={"Authorization": f"Bearer {ctx.config.current.runtime.console_token}"}) as client:
        response = await client.get("/v1/console/traces")
        assert response.status_code == 200
        summary = next(item for item in response.json()["items"] if item["batch"]["id"] == event.bat_id)
        assert "新成员加入" in summary["first_text"] and "项目群" in summary["first_text"]
        detail = (await client.get("/v1/console/traces/" + event.bat_id)).json()
        assert detail["events"][0]["kind"] == "member_joined"
