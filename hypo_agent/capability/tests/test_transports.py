import asyncio
from contextlib import asynccontextmanager
import json
import socket
import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from mcp.server.fastmcp import FastMCP
from adapters.readonly_real import OPS_STORAGE_INSPECT, OPS_STORAGE_MAINTAIN, WORKS_WRITES
from adapters.readonly_real.config import Settings
from adapters.readonly_real.storage_ops import CACHE_CLEANUP_TIMEOUT_S, MAINTENANCE_TIMEOUT_S
from hypo_agent.capability.transports import HttpTransport, McpTransport, status_result
from hypo_agent.schema import AgentError


@asynccontextmanager
async def fake_server(app):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="on"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(5):
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("假服务未能启动")
                await asyncio.sleep(.01)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 5)
        sock.close()


@pytest.mark.asyncio
async def test_http_fake_server_call_and_status(ctx):
    app, calls = FastAPI(), {}

    @app.post("/call")
    async def execute(body: dict):
        calls.setdefault(body["cap_id"], {"created": True, "args": body["args"]})
        return calls[body["cap_id"]]

    @app.get("/calls/{cap_id}")
    async def query(cap_id: str):
        return {"state": "ok", "result": calls[cap_id]} if cap_id in calls else {"state": "not_seen"}

    cap = ctx.capability.capability("booking.lessons.create").model_copy(deep=True)
    async with fake_server(app) as url, httpx.AsyncClient(base_url=url, trust_env=False) as http:
        cap.transport.type, cap.transport.endpoint = "http", url
        transport = HttpTransport(http)
        assert status_result(await transport.query(cap, "cap_http"))["state"] == "not_seen"
        result = await transport.call(cap, "cap_http", {"at": "周三"})
        assert await transport.call(cap, "cap_http", {"at": "周三"}) == result
        assert status_result(await transport.query(cap, "cap_http"))["result"] == result
    assert len(calls) == 1


@pytest.mark.parametrize("error", ["cap_id_conflict",
                                   "request_id_conflict", "business_conflict", "running", "unknown", None])
async def test_http_409_preserves_uncertain_results_and_rejects_business_conflicts(ctx, error):
    cap = ctx.capability.capability("booking.lessons.create").model_copy(deep=True)
    cap.transport.type, cap.transport.endpoint = "http", "http://bridge.test"
    body = {"error": error} if error is not None else {}
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(409, json=body))) as http:
        transport = HttpTransport(http)
        if error in ("running", "unknown", None):
            with pytest.raises(httpx.HTTPStatusError) as exc:
                await transport.call(cap, "cap_http", {})
            assert exc.value.response.status_code == 409
        else:
            with pytest.raises(AgentError) as exc:
                await transport.call(cap, "cap_http", {})
            assert exc.value.error.code == "invalid_request"
            assert exc.value.error.message == f"能力请求冲突（{error}）"


@pytest.mark.parametrize("uds", [False, True], ids=["http", "uds"])
async def test_core_call_timeout_exceeds_adapter_budgets_on_http_and_uds(ctx, tmp_path, monkeypatch, uds):
    max_works = Settings(works_timeout_s=60.0, works_write_timeout_s=60.0)
    budgets = {
        OPS_STORAGE_INSPECT: MAINTENANCE_TIMEOUT_S,
        OPS_STORAGE_MAINTAIN: CACHE_CLEANUP_TIMEOUT_S,
        **dict.fromkeys(WORKS_WRITES, max_works.works_timeout_s + max_works.works_write_timeout_s),
    }
    requests = []

    def adapter(request):
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"state": "ok", "result": {}})
        return httpx.Response(200, json={})

    cap = ctx.capability.capability("booking.lessons.create").model_copy(deep=True)
    cap.transport.type, cap.transport.endpoint = "http", "http://readonly-real"
    if uds:
        directory = tmp_path / "private"
        directory.mkdir(mode=0o700)
        cap.transport.unix_socket = str(directory / "adapter.sock")

        async def handle_uds(self, request):
            return adapter(request)

        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle_uds)
    with socket.socket(socket.AF_UNIX) as binding:
        if uds:
            binding.bind(cap.transport.unix_socket)
        async with httpx.AsyncClient(transport=httpx.MockTransport(adapter), timeout=10) as http:
            transport = HttpTransport(http)
            default = 20 if uds else 10
            assert await transport.call(cap, "cap_default", {}) == {}
            assert requests[-1].extensions["timeout"]["read"] == default
            for cap_id, budget in budgets.items():
                cap.id = cap_id
                assert await transport.call(cap, "cap_long", {}) == {}
                request = requests[-1]
                assert json.loads(request.content) == {"cap_id": "cap_long", "capability_id": cap_id, "args": {}}
                assert request.extensions["timeout"]["read"] > budget
                assert request.extensions["timeout"]["connect"] == default
                assert (await transport.query(cap, "cap_long"))["state"] == "ok"
                assert requests[-1].extensions["timeout"]["read"] == default


@pytest.mark.asyncio
async def test_mcp_fake_server_call_and_status(ctx):
    mcp, calls = FastMCP("样例能力", stateless_http=True, json_response=True), {}

    @mcp.tool(name="booking.lessons.create")
    async def execute(cap_id: str, args: dict) -> dict:
        calls.setdefault(cap_id, {"created": True, "args": args})
        return calls[cap_id]

    @mcp.tool(name="booking.lessons.create.status")
    async def query(cap_id: str) -> dict:
        return {"state": "ok", "result": calls[cap_id]} if cap_id in calls else {"state": "not_seen"}

    cap = ctx.capability.capability("booking.lessons.create").model_copy(deep=True)
    async with fake_server(mcp.streamable_http_app()) as url, httpx.AsyncClient(base_url=url, trust_env=False) as http:
        cap.transport.type, cap.transport.endpoint = "mcp", url + "/mcp"
        transport = McpTransport(http)
        assert status_result(await transport.query(cap, "cap_mcp"))["state"] == "not_seen"
        result = await transport.call(cap, "cap_mcp", {"at": "周三"})
        assert status_result(await transport.query(cap, "cap_mcp"))["result"] == result
    assert len(calls) == 1
