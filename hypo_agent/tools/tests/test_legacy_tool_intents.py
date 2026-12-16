import hashlib
import json
import pytest
from hypo_agent.schema import AgentError, ToolInvocation
from hypo_agent.tools import Tools
from hypo_agent.tools.tests.test_ask_tool_atomicity import ASK_ARGS


def fingerprint(invocation):
    return hashlib.sha256(json.dumps({"name": invocation.name,
        "arguments": invocation.arguments}, sort_keys=True).encode()).hexdigest()


@pytest.mark.asyncio
async def test_existing_stable_ask_restores_result(ctx, active_delivery, adapter_mock):
    node, delivery = active_delivery
    invocation = ToolInvocation(dlv_id=delivery.id, tool_call_id="existing-ask", name="ask.owner", arguments=ASK_ARGS)
    key = f"{delivery.id}:existing-ask"
    ask_id = ctx.tools.effect_id(key, "ask")
    from hypo_agent.schema import AskOwnerArgs
    await ctx.gate.ask(delivery.trace_id, node.id, AskOwnerArgs(**ASK_ARGS), ask_id=ask_id, notify=False)
    ctx.store.db.execute("INSERT INTO meta VALUES(?,?)", (f"tool_intent:{key}", json.dumps({
        "fingerprint": fingerprint(invocation), "version": 1, "legacy": False,
        "tool": "ask.owner", "arguments": ASK_ARGS, "effects": {"ask_id": ask_id}})))
    assert (await Tools(ctx).invoke(node.id, invocation))["ask_id"] == ask_id
    assert len(ctx.store.asks.list()) == 1
    assert len([r for r in adapter_mock.requests if r.method == "POST"]) == 1


@pytest.mark.asyncio
async def test_unqueryable_legacy_intent_really_notifies_director(ctx, active_delivery):
    node, delivery = active_delivery
    invocation = ToolInvocation(dlv_id=delivery.id, tool_call_id="legacy", name="archive.write",
        arguments={"kind": "object", "data": {}, "source_refs": ["evt_unknown"]})
    key = f"{delivery.id}:legacy"
    ctx.store.db.execute("INSERT INTO meta VALUES(?,?)", (f"tool_intent:{key}", fingerprint(invocation)))
    try:
        for _ in range(2):
            with pytest.raises(AgentError) as error:
                await Tools(ctx).invoke(node.id, invocation)
            assert error.value.error.code == "internal" and not error.value.error.retryable
        notes = [item for item in ctx.store.deliveries.list() if item.expect == "note"]
        assert len(notes) == 1 and notes[0].node_id == ctx.nodes.director().id
        assert notes[0].facts["dlv_id"] == delivery.id
        record = json.loads(ctx.store.db.execute("SELECT value FROM meta WHERE key=?",
                                                (f"tool_intent:{key}",)).fetchone()[0])
        assert record["state"] == "unknown" and record["unknown_note"] == notes[0].id
    finally:
        await ctx.runtime.stop()


@pytest.mark.asyncio
async def test_open_legacy_answer_is_queryable_and_can_continue(ctx, active_delivery):
    from hypo_agent.schema import AskOwnerArgs
    from hypo_agent.tools.intent import recover
    node, delivery = active_delivery
    ask = await ctx.gate.ask(delivery.trace_id, node.id, AskOwnerArgs(**ASK_ARGS), notify=False)
    record = {"tool": "ask.answer", "arguments": {"ask_id": ask.id},
              "effects": {"ask_id": ask.id}, "legacy": True}
    assert await recover(ctx.tools, f"{delivery.id}:answer", record, delivery) is None
    assert len(ctx.store.deliveries.list()) == 1
