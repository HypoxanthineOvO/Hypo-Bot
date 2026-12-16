import pytest
from unittest.mock import AsyncMock
from hypo_agent.gate.tests.test_recipient_v15 import group_context, delivery, request


@pytest.mark.asyncio
@pytest.mark.parametrize("stored,complete", [("null", False), ("false", False), ('"true"', False),
    ("1", False), ("invalid-json", False), ("true", True)])
async def test_only_boolean_true_marks_callback_complete_and_other_values_are_recoverable(group_context, stored, complete):
    ctx, node = group_context
    ctx.runtime.deliver = AsyncMock(side_effect=lambda item: item)
    ctx.outbound.send = AsyncMock(wraps=ctx.outbound.send)
    origin = delivery(ctx, node)
    pending = await ctx.gate.submit(request(node, origin))
    ask_id = pending.verdict.ask_id
    await ctx.gate.answer(ask_id, "同意", None, "console")
    sends = ctx.outbound.send.await_count
    hook = AsyncMock()
    ctx.ask_hooks.append(hook)
    ctx.store.db.execute("UPDATE meta SET value=? WHERE key=?", (stored, "gate:ask_done:" + ask_id))
    await ctx.gate.resume_decisions()
    assert ctx.gate.meta_get("gate:ask_done:" + ask_id) is True
    assert hook.await_count == (0 if complete else 1)
    assert ctx.outbound.send.await_count == sends
    assert len([item for item in ctx.store.deliveries.list() if item.expect == "note"]) == 1
