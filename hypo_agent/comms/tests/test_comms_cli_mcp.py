import json
import sys

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from hypo_agent.comms import cli, mcp_server
from hypo_agent.comms.client import CommsClient

ID = "inq_00000000000000000000000001"
TOOLS = {"comms_ask", "comms_wait", "comms_status", "comms_cancel", "comms_list", "memory_search", "memory_read"}


def test_cli_wait_long_polls_and_prints_only_json(monkeypatch, capsys):
    calls = []
    monkeypatch.setenv("HYPO_COMMS_URL", "http://core.test")
    monkeypatch.setenv("HYPO_COMMS_TOKEN", "test-cli-token")

    def handle(request):
        calls.append(request)
        assert request.headers["Authorization"] == "Bearer test-cli-token"
        assert request.url.path == f"/v1/comms/inquiries/{ID}/wait"
        return httpx.Response(200, json={"status": "answered" if len(calls) == 2 else "waiting_reply",
                                         "answer_text": "确认"})

    monkeypatch.setattr(cli, "CommsClient", lambda **kwargs: CommsClient(
        **kwargs, transport=httpx.MockTransport(handle)))
    assert cli.main(["wait", ID, "--timeout", "1"]) == 0
    output = capsys.readouterr()
    assert json.loads(output.out) == {"status": "answered", "answer_text": "确认"}
    assert not output.err and len(calls) == 2


def test_cli_all_commands_use_http_and_config_fallback(monkeypatch, capsys, tmp_path):
    calls = []
    monkeypatch.delenv("HYPO_COMMS_TOKEN", raising=False)
    (tmp_path / "runtime.yaml").write_text("console_token: fixture-config-token\n")

    def handle(request):
        calls.append(request)
        assert request.headers["Authorization"] == "Bearer fixture-config-token"
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(cli, "CommsClient", lambda **kwargs: CommsClient(
        **kwargs, transport=httpx.MockTransport(handle)))
    for command in (["ask", "owner", "哪个？", "--option", "一", "--option", "二", "--thread-id", "t1"],
                    ["send", "owner", "提醒", "--verbatim"], ["status", ID], ["cancel", ID],
                    ["list", "--status", "sent"], ["memory-search", "COURSE102", "--kinds", "object,issue", "--limit", "5"],
                    ["memory-read", "object", "obj_1"],
                    ["direct-notice", "owner", "紧急", "--reason", "直发"]):
        assert cli.main(["--config-dir", str(tmp_path), *command]) == 0
        assert json.loads(capsys.readouterr().out) == {"ok": True}
    assert [(req.method, req.url.path.removeprefix("/v1/comms")) for req in calls] == [
        ("POST", "/ask"), ("POST", "/ask"), ("GET", f"/inquiries/{ID}"),
        ("POST", f"/inquiries/{ID}/cancel"), ("GET", "/inquiries"),
        ("GET", "/memory/search"), ("GET", "/memory/object/obj_1"),
        ("POST", "/direct_send_notice"),
    ]
    assert json.loads(calls[0].content)["options"] == ["一", "二"]
    assert json.loads(calls[0].content)["thread_id"] == "t1"
    assert json.loads(calls[1].content)["mode"] == "notify"
    assert calls[5].url.params["q"] == "COURSE102"
    assert calls[5].url.params["kinds"] == "object,issue"
    assert calls[5].url.params["limit"] == "5"
    assert json.loads(calls[-1].content)["reason"] == "直发"


def test_comms_client_derives_url_and_token_from_env_config_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("HYPO_COMMS_URL", raising=False)
    monkeypatch.delenv("HYPO_COMMS_TOKEN", raising=False)
    monkeypatch.setenv("HYPO_COMMS_CONFIG_DIR", str(tmp_path))
    (tmp_path / "runtime.yaml").write_text("console_token: dir-token\nhost: 0.0.0.0\nport: 19999\n")
    client = CommsClient()
    assert client.token == "dir-token"
    assert client.url == "http://127.0.0.1:19999"


async def test_mcp_tools_forward_to_http(monkeypatch):
    requests = []
    monkeypatch.setenv("HYPO_COMMS_TOKEN", "test-mcp-token")

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"status": "waiting_reply"})

    server = mcp_server.create_server(lambda: CommsClient(
        url="http://core.test", transport=httpx.MockTransport(handle)))
    assert {tool.name for tool in await server.list_tools()} == TOOLS
    for name, args in (
        ("comms_ask", {"request": {"to": "owner", "text": "答复？", "caller": {"harness": "agy"}}}),
        ("comms_status", {"inquiry_id": ID}),
        ("comms_wait", {"inquiry_id": ID, "timeout_s": 0}),
        ("comms_cancel", {"inquiry_id": ID, "reason": "完成"}),
        ("comms_list", {"offset": 10}),
        ("memory_search", {"query": "COURSE102", "kinds": ["object", "issue"], "limit": 5}),
        ("memory_read", {"kind": "object", "item_id": "obj_1"}),
    ):
        _, result = await server.call_tool(name, args)
        assert result == {"status": "waiting_reply"}
    assert [req.url.path for req in requests] == [
        "/v1/comms/ask", f"/v1/comms/inquiries/{ID}", f"/v1/comms/inquiries/{ID}/wait",
        f"/v1/comms/inquiries/{ID}/cancel", "/v1/comms/inquiries",
        "/v1/comms/memory/search", "/v1/comms/memory/object/obj_1",
    ]
    assert requests[2].url.params["timeout_s"] == "0.0"
    assert requests[4].url.params["offset"] == "10"
    assert requests[5].url.params["kinds"] == "object,issue"


async def test_mcp_module_serves_stdio():
    parameters = StdioServerParameters(command=sys.executable, args=["-m", "hypo_agent.comms.mcp_server"])
    async with stdio_client(parameters) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        assert {tool.name for tool in (await session.list_tools()).tools} == TOOLS
