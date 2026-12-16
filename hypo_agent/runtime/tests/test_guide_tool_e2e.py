import pytest
import yaml
from hypo_agent.schema import Batch, Content, Delivery, Event, ToolCallDetail, new_id
from hypo_agent.runtime.tests.test_contract import settled


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["同意", "拒绝"])
async def test_real_session_guide_proposal_owner_answer_and_update_note(ctx, tmp_path, decision):
    node = next(node for node in ctx.store.nodes.list() if node.name == "GPU 模拟器项目")
    old = ctx.store.guides.require("project-guidance")
    body = "以后按阶段、已确认状态和时间说明进展。\n不猜测完成日期，保留这整段判断方式。"
    batch = Batch(id=new_id("bat"), place_key="console:owner", event_ids=[], opened_at=ctx.now(), status="routed")
    event = Event(id=new_id("evt"), kind="message", dedup_key=new_id("evt"), channel_id="console",
        occurred_at=ctx.now(), received_at=ctx.now(), bat_id=batch.id, content=[Content(type="text", text=body)])
    batch.event_ids = [event.id]
    ctx.store.batches.put(batch)
    ctx.store.events.put(event)
    scripts = tmp_path / "guide-scripts"
    scripts.mkdir()
    (scripts / "guide.yaml").write_text(yaml.safe_dump({"node": node.name, "cases": [
        {"expect": "note", "facts_type": "guide_updated", "steps": [
            {"type": "text", "data": {"text": "$facts.guide.body"}}]},
        {"expect": "note", "steps": [{"type": "text", "data": {"text": "已读请示处理结果。"}}]},
        {"expect": "reply", "steps": [{"type": "tool_call", "data": {"name": "archive.write", "arguments": {
            "kind": "guide", "data": {"id": old.id, "title": "项目进展判断方式", "applies_to": node.id,
            "body": body}, "source_refs": "$event_ids"}}}]}]}, allow_unicode=True))
    ctx.runtime.backend.fixtures = scripts
    source = Delivery(id=new_id("dlv"), trace_id=batch.id, node_id=node.id, events=[event],
                      expect="reply", reply_place="console:owner")
    try:
        await ctx.runtime.deliver(source)
        assert (await settled(ctx, ctx.runtime, source)).status == "finished"
        entries = ctx.store.journal.list(trace_id=batch.id)
        tool = next(ToolCallDetail.model_validate(item.detail) for item in entries if item.action == "tool_call")
        assert tool.result["status"] == "waiting_ask"
        expected = ctx.tools.effect_id(f"{source.id}:step-0", "ask")
        assert tool.result["ask_id"] == expected
        ask = ctx.store.asks.require(expected)
        assert ask.change.before == old.body and ask.change.after == body
        assert ask.context.quote == body and ask.status == "open"
        assert ctx.store.guides.require(old.id) == old
        await ctx.gate.answer(ask.id, decision, None, "console")
        current = ctx.store.guides.require(old.id)
        notes = [item for item in ctx.store.deliveries.list(trace_id=batch.id)
                 if (item.facts or {}).get("type") == "guide_updated"]
        if decision == "拒绝":
            assert current == old and ctx.store.guides.history(old.id) == [] and not notes
            return
        assert current.body == body and current.version == old.version + 1
        assert current.source_refs == [event.id] and ctx.store.guides.history(old.id) == [old]
        assert len(notes) == 1 and notes[0].node_id == node.id
        note = notes[0]
        assert note.facts == {"type": "guide_updated", "guide": current.model_dump(mode="json")}
        assert note.origin_dlv_id is None and note.person is None and note.reply_place is None
        assert (await settled(ctx, ctx.runtime, note)).status == "finished"
        assert any(item.refs.dlv_id == note.id and item.action == "session_output" and item.detail.get("text") == body
                   for item in ctx.store.journal.list(trace_id=batch.id))
    finally:
        await ctx.runtime.stop()
