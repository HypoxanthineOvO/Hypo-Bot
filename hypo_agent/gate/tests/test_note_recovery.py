import asyncio
import json
import httpx
import pytest
from hypo_agent.schema import *
from hypo_agent.gate.tests.test_recipient_v15 import delivery, request


class Interrupted(BaseException):
    pass


@pytest.mark.asyncio
async def test_callback_recovery_reuses_persisted_note_if_send_was_later_confirmed(ctx, adapter_mock):
    node = next(node for node in ctx.store.nodes.list() if "GPU" in node.name)
    node.base_labels, node.seen_labels = [], []
    ctx.store.nodes.put(node)
    origin = delivery(ctx, node)
    pending = await ctx.gate.submit(request(node, origin))
    healthy = False
    def handle(message):
        if message.method == "POST" and message.url.path.endswith("/v1/send"):
            if json.loads(message.content)["snd_id"] == pending.id:
                adapter_mock.handle(message)
                raise httpx.ReadTimeout("实际发出但未收到回执", request=message)
        if message.url.path.endswith("/v1/send/" + pending.id) and not healthy:
            return httpx.Response(503, json=Error(code="unavailable", message="查询暂不可用").model_dump())
        return adapter_mock.handle(message)
    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    ctx.config.current.runtime.retries = 0
    ctx.config.current.runtime.retry_interval_s = 0
    deliver_note = ctx.runtime.deliver
    async def interrupted(item):
        raise Interrupted()
    ctx.runtime.deliver = interrupted
    try:
        with pytest.raises(Interrupted):
            await ctx.gate.answer(pending.verdict.ask_id, "同意", None, "console")
        note = ctx.store.deliveries.require("dlv_note_" + pending.verdict.ask_id)
        assert note.facts["result"]["status"] == "unknown"
        assert not ctx.gate.ask_done(pending.verdict.ask_id)
        healthy = True
        await ctx.outbound.reconcile()
        assert ctx.store.sends.require(pending.id).status == "sent"
        ctx.runtime.deliver = deliver_note
        await ctx.gate.resume_decisions()
        await asyncio.gather(*ctx.runtime.workers.values())
        assert ctx.gate.ask_done(pending.verdict.ask_id)
        assert ctx.store.deliveries.require(note.id).facts == note.facts
        assert ctx.store.deliveries.require(note.id).status == "finished"
        assert len([item for item in ctx.store.deliveries.list() if item.expect == "note"]) == 1
    finally:
        await ctx.runtime.stop()
