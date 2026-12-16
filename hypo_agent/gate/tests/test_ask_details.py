import pytest
from unittest.mock import AsyncMock
from hypo_agent.schema import *
from hypo_agent.schema.journal_details import AskDetail
from hypo_agent.gate.tests.test_recipient_v15 import group_context, delivery, request


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["answer", "expire", "close"])
async def test_ask_details_snapshot_question_notice_reply_and_closure(group_context, ending):
    ctx, node = group_context
    ctx.runtime.deliver = AsyncMock(side_effect=lambda item: item)
    source = delivery(ctx, node)
    pending = await ctx.gate.submit(request(node, source))
    ask = ctx.store.asks.require(pending.verdict.ask_id)
    if ending == "answer":
        await ctx.gate.answer(ask.id, "同意", "这一次可以", "chat")
    elif ending == "expire":
        ctx.clock_offset_s += ctx.config.current.gate.ask_ttl_s + 1
        await ctx.gate.expire(ask.id)
    else:
        source.status = "failed"
        ctx.store.deliveries.put(source)
        await ctx.gate.close_delivery_asks(source.id, "这次处理超过时限")
    entries = [entry for entry in ctx.store.journal.list(limit=None)
        if entry.module == "E2" and entry.action == "ask" and entry.refs.ask_id == ask.id]
    details = [AskDetail.model_validate(entry.detail) for entry in entries]
    assert all(item.question == ask.question and item.context == ask.context and item.options == ask.options for item in details)
    assert all(item.urgency == ask.urgency and item.expires_at == ask.expires_at for item in details)
    assert all(item.blocks.kind == "send" and item.blocks.id == pending.id and "项目答复" in item.blocks.name for item in details)
    phases = {item.phase for item in details}
    assert {"created", "notice", "answered" if ending == "answer" else "expired" if ending == "expire" else "closed"} <= phases
    notice = next(item for item in details if item.phase == "notice")
    assert notice.notice_status == "sent"
    final = details[-1]
    assert final.status == ("answered" if ending == "answer" else "expired")
    if ending == "answer":
        assert final.answer.choice == "同意" and final.answer.note == "这一次可以" and final.via == "chat"
    elif ending == "close":
        assert final.close_reason == "这次处理超过时限" and final.answer is None
    else:
        assert final.answer is None and final.via is None


@pytest.mark.asyncio
async def test_ask_detail_keeps_full_proposed_change_and_capability_summary(group_context):
    ctx, node = group_context
    source = delivery(ctx, node)
    call = CapCall(id=new_id("cap"), trace_id=source.trace_id, dlv_id=source.id, from_node=node.id,
        capability_id="project.sessions.recent", args={"project": "GPU"}, status="received")
    ctx.store.cap_calls.put(call)
    args = AskOwnerArgs(question="要修改判断方式吗？", options=["同意", "拒绝"],
        context=AskContext(who="本人", where="控制台", quote="改一下", guess="待决定"),
        change=AskChange(subject="项目说明", before="旧文字全文", after="新文字全文"))
    ask = await ctx.gate.new_ask(source.trace_id, node.id, args, CapBlock(cap_id=call.id), notify=False)
    entry = next(entry for entry in ctx.store.journal.list(limit=None) if entry.refs.ask_id == ask.id)
    detail = AskDetail.model_validate(entry.detail)
    assert detail.change == args.change
    assert detail.blocks.kind == "capability" and detail.blocks.id == call.id
    assert "GPU" in detail.blocks.name and "recent" not in detail.blocks.name


@pytest.mark.asyncio
@pytest.mark.parametrize("via", ["chat", "console"])
async def test_nightly_notice_and_answer_detail_keep_actual_urgency_and_reply_channel(sent, via):
    args = AskOwnerArgs(question="今晚要整理吗？", options=["是", "否"], urgency="nightly",
        context=AskContext(who="助手", where="想法群", quote="整理记录", guess="等待决定"))
    ask = await sent.gate.ask("system", "core", args)
    rows = [entry for entry in sent.store.journal.list(limit=None) if entry.refs.ask_id == ask.id and entry.action == "ask"]
    notice = next(AskDetail.model_validate(row.detail) for row in rows if row.detail.get("phase") == "notice")
    assert notice.notice_status == "deferred" and notice.urgency == "nightly"
    await sent.gate.answer(ask.id, "是", None, via)
    final = [entry for entry in sent.store.journal.list(limit=None) if entry.refs.ask_id == ask.id and entry.action == "ask"][-1]
    detail = AskDetail.model_validate(final.detail)
    assert detail.via == detail.answer.via == via and detail.answer.choice == "是"


@pytest.mark.asyncio
async def test_failed_notice_retry_detail_records_actual_failure_and_does_not_invent_an_answer(sent):
    async def failed(request):
        request.status, request.last_error = "failed", Error(code="unavailable", message="适配器未连接", retryable=True)
        return sent.store.sends.put(request)
    sent.outbound.send = failed
    ask = await sent.gate.ask("system", "core", AskOwnerArgs(question="继续吗？", options=["是", "否"],
        context=AskContext(who="助手", where="测试", quote="待办", guess="待决定")))
    sent.clock_offset_s += 301
    await sent.gate.retry_notices()
    details = [AskDetail.model_validate(entry.detail) for entry in sent.store.journal.list(limit=None)
        if entry.refs.ask_id == ask.id and entry.detail.get("phase") == "notice"]
    assert len(details) == 2
    assert all(item.notice_status == "failed" and item.error.message == "适配器未连接" for item in details)
    assert all(item.answer is None and item.via is None and item.status == "open" for item in details)
