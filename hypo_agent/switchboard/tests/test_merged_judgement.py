from datetime import timedelta

import pytest

from hypo_agent.schema import Content, Event, Place
from .helpers import accept, mock_effects, pump


@pytest.mark.asyncio
@pytest.mark.parametrize("place,merged", [("project-group", False), ("unbound-room", True)])
async def test_switchboard_uses_one_request_and_caches_owner_when_unbound(ctx, monkeypatch, place, merged):
    mock_effects(ctx)
    ctx.config.current.judges.merge_owner_node = True
    calls = []
    judge_many = ctx.judge.judge_many

    async def capture(ids, inputs):
        calls.append((list(ids), inputs))
        return await judge_many(ids, inputs)

    monkeypatch.setattr(ctx.judge, "judge_many", capture)
    batch = await pump(ctx, await accept(ctx, place=place))
    assert batch.status not in {"failed", "waiting_judge"}
    assert len(calls) == 1
    assert calls[0][0] == ["matter", "about_owner", "needs_action", "urgent"] + (["owner_node"] if merged else [])
    if merged:
        assert list(calls[0][1]["_options"]) == ["owner_node"]
    else:
        assert batch.tags.owner_node[0].by == "binding"


def test_history_reads_only_earlier_accepted_messages_from_same_place_and_channel(ctx):
    when = ctx.now()
    place = Place(kind="group", id="paper", title="纸艺")

    def event(id_, seconds, *, channel="sim_qq", place=place, batch="old", kind="message", disposition="accepted"):
        return Event(id=id_, dedup_key=id_, bat_id=batch, received_at=when,
                     occurred_at=when + timedelta(seconds=seconds), channel_id=channel, place=place,
                     kind=kind, disposition=disposition, content=[Content(type="text",text=id_)])

    anchor = event("current", 0, batch="current")
    entries = [event("early",-3), event("wrong-channel",-1,channel="other"),
               event("wrong-place",-1,place=place.model_copy(update={"id":"wood"})),
               event("ignored",-1,disposition="ignored"), event("system",-1,kind="system"),
               event("this-batch",-1,batch="current"), event("latest",-1), event("future",1), anchor,
               event("late-insert",-2)]
    for item in entries:
        ctx.store.events.put(item)
    assert [e.id for e in ctx.store.messages_before(anchor, 8)] == ["early","latest"]
    assert [e.id for e in ctx.store.messages_before(anchor, 1)] == ["latest"]
