from datetime import timedelta

import pytest

from hypo_agent.archive import deadlines
from hypo_agent.console.actions import digest
from hypo_agent.schema import AgentError, ArchiveWriteArgs, Delivery, Event, Guide, Sender, new_id
from hypo_agent.schema.guide_parameters import GuideParameters
from hypo_agent.switchboard.state import load


def report(ctx, kind="vague_asap", owner=False, echo=False, **changes):
    node = ctx.nodes.director()
    event = Event(id=new_id("evt"), kind="message", dedup_key=new_id("evt"),
        channel_id="console" if owner else "sim_wechat_owner", occurred_at=ctx.now(),
        received_at=ctx.now(), bat_id=new_id("bat"))
    if echo:
        event.seen_from, event.from_self = "assistant", True
        event.channel_id = "sim_qq"
        event.sender = Sender(account="owner-qq", display_name="本人")
    ctx.store.events.put(event)
    delivery = Delivery(id=new_id("dlv"), trace_id=event.bat_id, node_id=node.id, events=[event], expect="task")
    args = ArchiveWriteArgs(kind="deadline", source_refs=[event.id],
        data={"kind": kind, "event_id": event.id, "title": "提交试验报告", **changes})
    return node, delivery, args


def enable(ctx):
    ctx.store.guides.put(Guide(id="habits-a-deadline", applies_to="all", body="档案字段",
        confirmed_at=ctx.now(), version=1, parameters=GuideParameters(deadline={
            "vague_asap_policy": "ask_owner_batch", "owner_question": "预期哪天完成？今天、明天还是其他日期？"})))


@pytest.mark.asyncio
async def test_vague_deadlines_are_delivered_in_nightly_digest(ctx, adapter_mock):
    node, delivery, args = report(ctx)
    with pytest.raises(AgentError, match="未启用"):
        deadlines.record(ctx, node, delivery, args)
    enable(ctx)
    first = deadlines.record(ctx, node, delivery, args)
    assert deadlines.record(ctx, node, delivery, args) == first
    node, delivery, args = report(ctx, title="整理会议记录")
    second = deadlines.record(ctx, node, delivery, args)
    assert {item.event_id for item in digest(ctx).deadline_questions} == {first.id, second.id}
    assert "今天、明天" in digest(ctx).deadline_question_prompt
    sent = await ctx.gate.flush_digest("trace")
    assert sent.status == "sent" and "待问截止" in sent.content[0].text
    snapshot = load(ctx, "gate:digest_deadlines:trace")
    assert "整理会议记录" in snapshot["text"] and "提交试验报告" in snapshot["text"]
    assert "今天、明天" in snapshot["text"]
    assert len(adapter_mock.sent) == 1
    node, delivery, args = report(ctx, "explicit", owner=True, for_event_id=first.id,
        due_at=(ctx.now() + timedelta(days=1)).isoformat())
    deadlines.record(ctx, node, delivery, args)
    assert [item.event_id for item in digest(ctx).deadline_questions] == [second.id]
    assert (await ctx.gate.flush_digest("trace")).id == sent.id
    assert load(ctx, "gate:digest_deadlines:trace") == snapshot
    assert len(adapter_mock.sent) == 1


@pytest.mark.parametrize("echo", [False, True])
def test_deadline_cannot_be_closed_by_a_peer_or_assistant_echo(ctx, echo):
    enable(ctx)
    original = deadlines.record(ctx, *report(ctx))
    node, delivery, args = report(ctx, "explicit", echo=echo, for_event_id=original.id, due_at=ctx.now().isoformat())
    if echo:
        assert ctx.switchboard.identify(delivery.events[0])[1]
    with pytest.raises(AgentError, match="本人的时间答复"):
        deadlines.record(ctx, node, delivery, args)
    assert [item.event_id for item in deadlines.pending(ctx)] == [original.id]


def test_deadline_must_be_structured_and_source_in_current_delivery(ctx):
    enable(ctx)
    node, delivery, args = report(ctx, due_at=ctx.now().isoformat())
    with pytest.raises(AgentError, match="日期格式"):
        deadlines.record(ctx, node, delivery, args)
    node, delivery, args = report(ctx)
    delivery.events = []
    with pytest.raises(AgentError, match="本次交付"):
        deadlines.record(ctx, node, delivery, args)
    assert not deadlines.pending(ctx)


def test_mcp_archive_write_schema_has_deadline_and_correction():
    from jsonschema import Draft202012Validator
    from hypo_agent.tools.mcp_schema import archive_write_input

    validator = Draft202012Validator(archive_write_input(ArchiveWriteArgs))
    validator.validate({"kind": "correction", "data": {"supersedes": "qt_original"}, "source_refs": ["evt_correction"]})
    validator.validate({"kind": "deadline", "source_refs": ["evt_source"], "data": {
        "kind": "explicit", "event_id": "evt_source", "title": "交报告", "due_at": "2026-11-24T18:00:00+08:00",
    }})
    assert not validator.is_valid({"kind": "correction", "data": {}, "source_refs": ["evt_correction"]})
