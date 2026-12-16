import json
from pathlib import Path
import shutil
import httpx
import pytest
import yaml
from hypo_agent.core import create_app
from hypo_agent.schema import AdapterCapabilities, AdapterSend, Error, now


@pytest.fixture(scope="session", autouse=True)
def isolate_test_database():
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("HYPO_AGENT_DB_PATH", raising=False)
        yield


class AdapterHttpMock:
    """只在内存模拟适配器；sent 保留完整 AdapterSend（含附件元数据和 topic）。

    requests 保留原始请求，便于断言实际 wire 和发送次数；不会读取附件或连接真实渠道。
    """
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.sent: dict[tuple, tuple[AdapterSend, str]] = {}
        self.last_sent: dict[tuple, str] = {}

    def client(self):
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle), timeout=10)

    def handle(self, request):
        self.requests.append(request)
        prefix, marker, endpoint = request.url.path.partition("/v1/")
        channel = (request.url.scheme, request.url.netloc, prefix)
        read_only = prefix.rstrip("/").endswith("sim_wechat_owner")
        if marker and request.method == "POST" and endpoint == "send":
            if read_only:
                return self.error(403, "forbidden", "测试中的本人渠道只读")
            try:
                payload = AdapterSend.model_validate(json.loads(request.content))
            except (ValueError, TypeError):
                return self.error(400, "invalid_request", "发送请求不正确")
            key = (*channel, payload.snd_id)
            previous = self.sent.get(key)
            if previous and previous[0] != payload:
                return self.error(409, "duplicate", "同一发送编号的内容不一致")
            if not previous:
                self.sent[key] = (payload, f"mock-message-{len(self.sent) + 1}")
                self.last_sent[channel] = now().isoformat()
            return httpx.Response(200, json={"channel_message_id": self.sent[key][1]})
        if marker and request.method == "GET" and endpoint.startswith("send/"):
            previous = self.sent.get((*channel, endpoint[len("send/"):]))
            return httpx.Response(200, json={"state": "sent", "channel_message_id": previous[1]}
                                  if previous else {"state": "not_seen"})
        if marker and request.method == "GET" and endpoint == "capabilities":
            capabilities = AdapterCapabilities(can_send=not read_only, can_send_file=not read_only,
                                               read_only=read_only)
            return httpx.Response(200, json=capabilities.model_dump())
        if marker and request.method == "GET" and endpoint == "health":
            return httpx.Response(200, json={"ok": True, "last_sent_at": self.last_sent.get(channel)})
        # 未登记的业务 HTTP 同样不能落到真实网络；需要的包显式覆盖此传输。
        raise httpx.ConnectError("单元测试未登记这个 HTTP 请求", request=request)

    @staticmethod
    def error(status, code, message):
        return httpx.Response(status, json=Error(code=code, message=message).model_dump(exclude_none=True))


@pytest.fixture
def adapter_mock():
    return AdapterHttpMock()


@pytest.fixture(scope="session")
def demo_seed_dir():
    return Path(__file__).resolve().parent / "fixtures" / "seed-demo"


@pytest.fixture
def demo_config(tmp_path, demo_seed_dir):
    config = tmp_path / "demo-config"
    shutil.copytree(demo_seed_dir.parents[1] / "config", config)
    runtime = config / "runtime.yaml"
    data = yaml.safe_load(runtime.read_text())
    data["seed_dir"] = str(demo_seed_dir)
    runtime.write_text(yaml.safe_dump(data))
    return config


@pytest.fixture
async def ctx(tmp_path, adapter_mock, demo_config):
    app = create_app(demo_config, tmp_path / "data")
    context = app.state.ctx
    await context.http.aclose()
    context.http = adapter_mock.client()
    try:
        yield context
    finally:
        await context.gate.drain_background()
        await context.close_http()
        context.store.close()


@pytest.fixture
def active_delivery(ctx):
    from hypo_agent.schema import Delivery, new_id
    node = ctx.nodes.director()
    delivery = Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=node.id,
                        events=[], expect="reply", reply_place="console:owner", status="submitted")
    ctx.store.deliveries.put(delivery)
    return node, delivery
