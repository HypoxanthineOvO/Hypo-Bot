import httpx
import pytest
from hypo_agent.core import create_app
from hypo_agent.schema import TOOL_MODELS


@pytest.mark.asyncio
async def test_official_mcp_lists_all_tools_with_node_bearer(tmp_path, demo_config):
    app = create_app(demo_config, tmp_path / "data")
    ctx = app.state.ctx
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:1") as client:
            payload = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-03-26", "capabilities": {},
                "clientInfo": {"name": "contract-test", "version": "1"}}}
            assert (await client.post("/mcp/", json=payload)).status_code == 401
            token = ctx.tools.node_token(ctx.nodes.director().id)
            client.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"})
            response = await client.post("/mcp/", json=payload)
            assert response.status_code == 200, response.text
            protocol = response.json()["result"]["protocolVersion"]
            client.headers["MCP-Protocol-Version"] = protocol
            client.headers["MCP-Session-Id"] = response.headers["MCP-Session-Id"]
            await client.post("/mcp/", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
            response = await client.post("/mcp/", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            assert response.status_code == 200, response.text
            names = {tool["name"] for tool in response.json()["result"]["tools"]}
            assert names == set(TOOL_MODELS)
            assert {"outbox.send", "commentary.say", "context.messages", "context.notices", "task.list",
                    "issue.create", "issue.list", "worker.inject", "grant.standing"} <= names
