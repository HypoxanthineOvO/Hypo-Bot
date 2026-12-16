from unittest.mock import AsyncMock

import pytest

from hypo_agent.outbound import Outbound
from hypo_agent.stickers import AUTO_PREFIX
from hypo_agent.schema import GateVerdict, Label, PlaceTarget, SendContent, SendRequest, new_id


async def test_recover_block_notice_on_console_without_external_fallback(ctx, monkeypatch):
    ctx.config.current.notify.info = ctx.config.current.notify.important
    external = AsyncMock(side_effect=AssertionError("不能访问外部渠道"))
    monkeypatch.setattr(ctx.http, "request", external)
    request = SendRequest(id=new_id("snd"), trace_id="system", from_node="core", kind="say",
        target=PlaceTarget(place="sim_qq:project-group"), content=[SendContent(type="text", text="原文")],
        content_hash="test", extra_labels=[Label(info_class="unclassified")])
    verdict = GateVerdict(decision="block", reason="测试裁决", failed_labels=request.extra_labels)
    monkeypatch.setattr(ctx.gate, "verdict", AsyncMock(side_effect=[verdict,
        GateVerdict(decision="allow", reason="本人通知")]))
    submit = ctx.gate.submit
    with monkeypatch.context() as scoped:
        scoped.setattr(ctx.gate, "submit", AsyncMock(side_effect=RuntimeError("模拟落盘后中断")))
        with pytest.raises(RuntimeError, match="模拟落盘后中断"):
            await submit(request)
    notice = ctx.store.sends.require("snd_gate_block_" + request.id)
    assert notice.status == "received"
    assert ctx.store.sends.require(request.id).status == "blocked"

    ctx.outbound = Outbound(ctx)
    await ctx.gate.resume_requests()
    assert ctx.store.sends.require(notice.id).status == "sent"
    assert ctx.store.get_send_route(notice.id) == "console:owner"
    assert ctx.store.sends.require(request.id).status == "blocked"
    assert not ctx.store.asks.list()
    external.assert_not_awaited()


async def test_blocked_automatic_sticker_is_journaled_without_console_notice(ctx, monkeypatch):
    origin = SendRequest(id=new_id("snd"), trace_id="system", from_node="core", kind="say",
        target=PlaceTarget(place="sim_qq:project-group"), content=[SendContent(type="text", text="原文")],
        content_hash="origin")
    ctx.store.sends.put(origin)
    request = origin.model_copy(update={
        "id": AUTO_PREFIX + origin.id, "origin_snd_id": origin.id, "extra_labels": [Label(info_class="readonly_private")],
        "content": [SendContent(type="sticker", sticker_id="fixture")], "content_hash": "sticker",
    })
    send = AsyncMock(side_effect=AssertionError("被拦截的自动表情不产生发送"))
    monkeypatch.setattr(ctx.outbound, "send", send)

    result = await ctx.gate.submit(request)
    assert result.status == "blocked" and result.verdict.decision == "block"
    assert ctx.store.sends.get("snd_gate_block_" + request.id) is None
    assert any(entry.refs.snd_id == request.id and entry.outcome == "skipped"
               for entry in ctx.store.journal.list(trace_id="system"))
    send.assert_not_awaited()
