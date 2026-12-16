import pytest
from hypo_agent.tools.tests.mcp_support import MCPConnection
from hypo_agent.schema import Delivery, SessionEvent, new_id


@pytest.fixture
async def mcp_connection(ctx):
    connection = MCPConnection(ctx)
    try:
        yield await connection.start()
    finally:
        await connection.stop()


@pytest.mark.asyncio
async def test_mcp_runtime_does_not_execute_observed_tool_again(ctx, active_delivery, mcp_connection):
    node, delivery = active_delivery
    ctx.runtime.backend.tools_via = "mcp"
    async def events(ref, after):
        yield SessionEvent(session_ref=ref, seq=1, type="tool_call", dlv_id=delivery.id,
            data={"name": "task.open", "tool_call_id": "bottom-call", "arguments": {"title": "只登记一次", "brief": "测试"}})
    ctx.runtime.events = events
    await ctx.runtime._consume("test-session", node.id)
    assert not ctx.store.tasks.list()
    result = await mcp_connection[0].call_tool("task.open", {"title": "只登记一次", "brief": "测试"})
    assert not result.isError
    assert result.structuredContent["task"]["trace_id"] == delivery.trace_id
    assert len(ctx.store.tasks.list()) == 1


@pytest.mark.asyncio
async def test_standard_mcp_without_active_delivery_is_forbidden(ctx, mcp_connection):
    result = await mcp_connection[0].call_tool("task.open", {"title": "不能登记", "brief": "测试"})
    assert result.isError and result.structuredContent["code"] == "forbidden"
    assert not ctx.store.tasks.list()


@pytest.mark.asyncio
async def test_standard_mcp_refuses_ambiguous_active_deliveries(ctx, active_delivery, mcp_connection):
    node, first = active_delivery
    second = first.model_copy(update={"id": new_id("dlv")})
    ctx.store.deliveries.put(second)
    result = await mcp_connection[0].call_tool("task.open", {"title": "不能猜派送", "brief": "测试"})
    assert result.isError and result.structuredContent["code"] == "forbidden"
    assert not ctx.store.tasks.list()


@pytest.mark.asyncio
async def test_rebuild_revokes_old_mcp_token_before_next_delivery(ctx, active_delivery, mcp_connection):
    node, first = active_delivery
    client, http, session_id, protocol = mcp_connection
    old = ctx.tools.node_token(node.id)
    first.status = "failed"
    ctx.store.deliveries.put(first)
    await ctx.runtime.rebuild(node, ctx.nodes.bootstrap(node))
    next_item = first.model_copy(update={"id": new_id("dlv"), "status": "submitted"})
    ctx.store.deliveries.put(next_item)
    assert ctx.tools.node_token(node.id) != old
    body = {"jsonrpc": "2.0", "id": 992, "method": "tools/call", "params": {
        "name": "task.open", "arguments": {"title": "旧会话不得执行", "brief": "测试"}}}
    response = await http.post("http://127.0.0.1:1/mcp/", json=body, headers={
        "MCP-Session-Id": session_id(), "MCP-Protocol-Version": protocol})
    assert response.status_code == 401
    assert not ctx.store.tasks.list()


@pytest.mark.asyncio
async def test_retry_same_mcp_request_uses_saved_result(ctx, active_delivery, mcp_connection):
    client, http, session_id, protocol = mcp_connection
    body = {"jsonrpc": "2.0", "id": 991, "method": "tools/call", "params": {
        "name": "task.open", "arguments": {"title": "请求重试", "brief": "测试"}}}
    headers = {"MCP-Session-Id": session_id(), "MCP-Protocol-Version": protocol}
    first = await http.post("http://127.0.0.1:1/mcp/", json=body, headers=headers)
    second = await http.post("http://127.0.0.1:1/mcp/", json=body, headers=headers)
    assert first.status_code == second.status_code == 200
    assert not first.json()["result"].get("isError")
    assert second.json()["result"] == first.json()["result"]
    assert len(ctx.store.tasks.list()) == 1
