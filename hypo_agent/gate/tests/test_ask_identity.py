import pytest
from hypo_agent.schema import AskContext, AskOwnerArgs, new_id


def question():
    return AskOwnerArgs(question="处理吗？", context=AskContext(
        who="助手", where="草稿", quote="待办", guess="需要决定"), options=["同意", "拒绝"])


@pytest.mark.asyncio
async def test_stable_ask_id_does_not_create_or_notify_twice(ctx, adapter_mock):
    ask_id = new_id("ask")
    first = await ctx.gate.ask("system", "core", question(), ask_id=ask_id)
    second = await ctx.gate.ask("system", "core", question(), ask_id=ask_id)
    assert first.id == second.id == ask_id and len(ctx.store.asks.list()) == 1
    assert len([r for r in adapter_mock.requests if r.method == "POST"]) == 1


@pytest.mark.asyncio
async def test_unnotified_ask_can_be_sent_once_after_transaction_or_by_retry(ctx, adapter_mock):
    ask_id = new_id("ask")
    with ctx.store.transaction():
        ask = await ctx.gate.ask("system", "core", question(), ask_id=ask_id, notify=False)
        assert ask.id == ask_id and not adapter_mock.requests
    await ctx.gate.retry_notices()
    await ctx.gate.send_ask_notice(ask_id)
    assert len([r for r in adapter_mock.requests if r.method == "POST"]) == 1
