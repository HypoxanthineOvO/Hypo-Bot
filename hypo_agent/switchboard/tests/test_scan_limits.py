from datetime import timedelta
import pytest
from hypo_agent.schema import Batch, Event, Place, Content, new_id
from hypo_agent.switchboard.state import initial_tags
from .helpers import accept, mock_effects, pump


def cap_default(monkeypatch, repository, limit=2):
    original = repository.list
    calls = []
    def capped(**kwargs):
        calls.append(kwargs.copy())
        kwargs.setdefault("limit", limit)
        return original(**kwargs)
    monkeypatch.setattr(repository, "list", capped)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["closed", "waiting_judge"])
async def test_pending_batch_after_history_is_not_truncated(ctx, monkeypatch, status):
    mock_effects(ctx)
    for _ in range(2):
        ctx.store.batches.put(Batch(id=new_id("bat"), place_key="sim_qq:project-group",
            event_ids=[], opened_at=ctx.now() - timedelta(seconds=60),
            closed_at=ctx.now() - timedelta(seconds=50), status="done", stage="B4"))
    pending = await accept(ctx)
    if status == "waiting_judge":
        pending.status, pending.stage = status, "B1"
        pending.tags = initial_tags(ctx, ctx.store.events.require(pending.event_ids[-1]))
        ctx.store.batches.put(pending)
    calls = cap_default(monkeypatch, ctx.store.batches)
    assert (await pump(ctx, pending)).status == "routed"
    assert ctx.runtime.deliver.call_count == 1
    scans = [call for call in calls if "status_in" in call]
    assert scans and all(set(call["status_in"]) == {"closed", "waiting_judge"}
                         and call.get("limit", 2) is None for call in scans)


@pytest.mark.asyncio
async def test_tick_checks_every_open_batch_past_default_limit(ctx, monkeypatch):
    ids = []
    for index in range(3):
        bat_id, evt_id = new_id("bat"), new_id("evt")
        event = Event(id=evt_id, bat_id=bat_id, kind="message", dedup_key=evt_id,
            occurred_at=ctx.now(), received_at=ctx.now(), channel_id="sim_qq",
            place=Place(id=f"open-{index}", kind="group", title="测试场所"),
            content=[Content(type="text", text="你好")])
        ctx.store.events.put(event)
        ctx.store.batches.put(Batch(id=bat_id, place_key=f"sim_qq:open-{index}",
            event_ids=[evt_id], opened_at=event.received_at, status="open"))
        ids.append(bat_id)
    calls = cap_default(monkeypatch, ctx.store.batches)
    ctx.clock_offset_s += ctx.config.current.routing.rhythm.window_s + 1
    await ctx.switchboard.tick()
    assert all(ctx.store.batches.require(id).status == "closed" for id in ids)
    assert all(call.get("limit", 2) is None and call["status"] == "open" for call in calls)
