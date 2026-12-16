import pytest
from hypo_agent.schema import Event, Place, Content, new_id
from .helpers import mock_effects, pump


@pytest.mark.asyncio
async def test_console_is_owner_without_account_and_gets_task_ack(ctx):
    mock_effects(ctx)
    ctx.config.current.routing.quick_ack_text = "我来处理。"
    ctx.config.current.routing.quick_ack_delay_s = 0
    event = Event(id=new_id("evt"), kind="message", dedup_key=new_id("evt"), channel_id="console",
        occurred_at=ctx.now(), received_at=ctx.now(), bat_id="pending",
        place=Place(id="owner", kind="direct", title="控制台"), content=[Content(type="text", text="帮我安排任务")])
    batch = ctx.switchboard.assign(event)
    event.bat_id = batch.id
    with ctx.store.transaction():
        ctx.store.events.put(event)
        ctx.store.batches.put(batch)
    result = await pump(ctx, batch)
    assert result.tags.from_owner and result.tags.to_assistant
    assert result.tags.person.person_id == ctx.owner().id and result.tags.person.level == 4
    request = ctx.gate.submit.call_args.args[0]
    assert request.id == f"snd_ack_{batch.id}" and request.target.place == "console:owner"
