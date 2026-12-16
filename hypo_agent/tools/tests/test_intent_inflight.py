import pytest
from hypo_agent.schema import ToolInvocation, AgentError
from hypo_agent.tools import Tools


@pytest.mark.asyncio
@pytest.mark.parametrize("name,status", [("outbox.send", "sending"), ("outbox.send", "unknown"),
    ("outbox.send", "approved"),
    ("capability.call", "running"), ("capability.call", "unknown")])
async def test_inflight_effect_can_be_replayed_after_recovery(ctx, active_delivery, monkeypatch, name, status):
    node, delivery = active_delivery
    effects = []
    async def pending_effect(item):
        effects.append(item.id)
        item.status = status
        repository = ctx.store.sends if name == "outbox.send" else ctx.store.cap_calls
        repository.put(item)
        return item
    if name == "outbox.send":
        monkeypatch.setattr(ctx.gate, "submit", pending_effect)
        arguments = {"target": {"owner_tier": "info"}, "content": []}
    else:
        monkeypatch.setattr(ctx.capability, "call", pending_effect)
        arguments = {"capability_id": "project.sessions.recent", "args": {}}
    invocation = ToolInvocation(dlv_id=delivery.id, tool_call_id="inflight", name=name, arguments=arguments)
    for tools in (ctx.tools, Tools(ctx)):
        with pytest.raises(AgentError) as exc:
            await tools.invoke(node.id, invocation)
        assert exc.value.error.code == "unavailable" and exc.value.error.retryable
    assert len(effects) == 1
    assert ctx.store.db.execute("SELECT 1 FROM tool_results").fetchone() is None
    repository = ctx.store.sends if name == "outbox.send" else ctx.store.cap_calls
    item = repository.require(effects[0])
    if name == "outbox.send":
        item.status, item.channel_message_id = "sent", "mock-recovered"
    else:
        item.status, item.result = "ok", {"files": [{"id": "fil_recovered"}]}
    repository.put(item)
    result = await Tools(ctx).invoke(node.id, invocation)
    assert result["status"] == ("sent" if name == "outbox.send" else "ok")
    assert len(effects) == 1
