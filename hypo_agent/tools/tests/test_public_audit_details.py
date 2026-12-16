import pytest
from hypo_agent.schema import AgentError, ToolInvocation, ToolCallDetail


@pytest.mark.asyncio
async def test_success_duplicate_and_rejection_details_use_public_model(ctx, active_delivery):
    node, delivery = active_delivery
    call = ToolInvocation(dlv_id=delivery.id, tool_call_id="detail", name="task.open",
                          arguments={"title": "记录明细", "brief": "等待处理"})
    result = await ctx.tools.invoke(node.id, call)
    assert await ctx.tools.invoke(node.id, call) == result
    bad = call.model_copy(update={"tool_call_id": "invalid", "arguments": {}})
    with pytest.raises(AgentError):
        await ctx.tools.invoke(node.id, bad)
    entries = [entry for entry in ctx.store.journal.list(trace_id=delivery.trace_id) if entry.action == "tool_call"]
    assert len(entries) == 3
    values = [ToolCallDetail.model_validate(entry.detail) for entry in entries]
    assert [value.duplicate for value in values] == [False, True, False]
    assert values[0].result == values[1].result == result
    assert values[2].result and "工具参数不正确" in str(values[2].result)
    assert all(value.tool_name == "task.open" and value.latency_ms == entry.duration_ms
               for value, entry in zip(values, entries))


@pytest.mark.asyncio
async def test_recovering_detail_keeps_error_result_and_hides_secrets(ctx, active_delivery, monkeypatch):
    node, delivery = active_delivery
    async def interrupted(*args):
        raise AgentError("unavailable", "暂时没有得到结果，请稍后再试", True)
    monkeypatch.setattr(ctx.tools, "dispatch", interrupted)
    call = ToolInvocation(dlv_id=delivery.id, tool_call_id="pending-detail", name="capability.call", arguments={
        "capability_id": "project.sessions.recent", "args": {"Authorization": "Bearer never-log-this",
        "nested": [{"api_key": "never-log-key", "password": "never-log-password"}]}})
    with pytest.raises(AgentError):
        await ctx.tools.invoke(node.id, call)
    entry = next(entry for entry in ctx.store.journal.list(trace_id=delivery.trace_id) if entry.action == "tool_call")
    value = ToolCallDetail.model_validate(entry.detail)
    assert "暂时没有得到结果" in str(value.result)
    assert all(secret not in str(value) for secret in ("never-log-this", "never-log-key", "never-log-password"))


@pytest.mark.asyncio
async def test_accounts_use_shared_name_replacement_in_actual_parameters_and_result(ctx, active_delivery, monkeypatch):
    node, delivery = active_delivery
    owner = ctx.owner()
    account = owner.accounts[0].account
    async def echoed(*args):
        return {"status": "ok", "data": {"account": account}, "labels": []}
    monkeypatch.setattr(ctx.tools, "dispatch", echoed)
    await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="account-detail",
        name="capability.call", arguments={"capability_id": "project.sessions.recent", "args": {"account": account}}))
    entry = next(entry for entry in ctx.store.journal.list(trace_id=delivery.trace_id) if entry.action == "tool_call")
    detail = ToolCallDetail.model_validate(entry.detail)
    assert detail.arguments["args"]["account"] == owner.name
    assert detail.result["data"]["account"] == owner.name


@pytest.mark.asyncio
async def test_unknown_candidate_accounts_are_scrubbed_before_journal(ctx, active_delivery, monkeypatch):
    node, delivery = active_delivery
    candidate = {"accounts": [{"channel_id": "sim_qq", "account": "private-candidate-account"}],
                 "nested": {"account": "second-private-candidate", "token": "never-log-token"}}
    async def echoed(*args):
        return {"status": "ok", "data": candidate, "labels": []}
    monkeypatch.setattr(ctx.tools, "dispatch", echoed)
    await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="unknown-account-detail",
        name="capability.call", arguments={"capability_id": "project.sessions.recent", "args": candidate}))
    entry = next(entry for entry in ctx.store.journal.list(trace_id=delivery.trace_id) if entry.action == "tool_call")
    detail = ToolCallDetail.model_validate(entry.detail)
    for value in (detail.arguments["args"], detail.result["data"]):
        assert value["accounts"] == [{"channel_id": "sim_qq", "account": "未登记的账号"}]
        assert value["nested"] == {"account": "未登记的账号", "token": "已隐藏"}
    assert "private-candidate" not in str(detail) and "never-log-token" not in str(detail)
