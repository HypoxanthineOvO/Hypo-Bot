import httpx
import pytest
from fastapi import FastAPI
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from hypo_agent.schema import TOOL_MODELS


@pytest.mark.asyncio
async def test_official_client_initialize_list_call(ctx, active_delivery):
    app = FastAPI()
    ctx.tools.register(app)
    node, delivery = active_delivery
    await ctx.tools.start()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                headers={"Authorization": "Bearer " + ctx.tools.node_token(node.id)}) as http:
            async with streamable_http_client("http://127.0.0.1:1/mcp/", http_client=http) as (read, write, _):
                async with ClientSession(read, write) as client:
                    initialized = await client.initialize()
                    assert initialized.serverInfo.name == "Hypo-Bot tools"
                    tools = (await client.list_tools()).tools
                    assert {tool.name for tool in tools} == set(TOOL_MODELS)
                    for tool in tools:
                        assert tool.inputSchema == TOOL_MODELS[tool.name][0].model_json_schema()
                    result = await client.call_tool("task.open", {"title": "测试任务", "brief": "只登记"},
                        meta={"dlv_id": delivery.id, "tool_call_id": "mcp-task"})
                    assert not result.isError
                    task = result.structuredContent["task"]
                    assert task["owner_node"] == node.id and task["trace_id"] == delivery.trace_id
                    repeated = await client.call_tool("task.open", {"title": "测试任务", "brief": "只登记"},
                        meta={"dlv_id": delivery.id, "tool_call_id": "mcp-task"})
                    assert repeated.structuredContent == result.structuredContent
                    assert len(ctx.store.tasks.list()) == 1
                    forbidden = await client.call_tool("task.open", {"title": "冒充", "brief": "测试",
                        "from_node": "nd_other"}, meta={"dlv_id": delivery.id, "tool_call_id": "spoof"})
                    assert forbidden.isError and forbidden.structuredContent["code"] == "invalid_request"
                    missing_meta = await client.call_tool("capability.list", {})
                    assert not missing_meta.isError
                    delivery.status = "finished"
                    ctx.store.deliveries.put(delivery)
                    late = await client.call_tool("capability.list", {},
                        meta={"dlv_id": delivery.id, "tool_call_id": "late"})
                    assert late.isError and late.structuredContent["code"] == "forbidden"
    finally:
        await ctx.tools.stop()
