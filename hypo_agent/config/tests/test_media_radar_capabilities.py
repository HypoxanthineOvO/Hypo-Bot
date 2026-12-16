import json
from pathlib import Path
import shutil

import httpx
from jsonschema import Draft202012Validator
import pytest
import yaml

from hypo_agent.config.capability_profile import check_capabilities
from hypo_agent.config.loader import load
from hypo_agent.config.runtime import CapabilitiesConfig
from hypo_agent.schema import ToolInvocation, Transport


CONFIG_DIR = Path(__file__).resolve().parents[3] / "config"
LOOPBACK = Transport(type="http", endpoint="http://127.0.0.1:18890")
DEDUP = "radar.event.dedup"
RADAR_INPUTS = {
    "media.video.analyze": ("media_content", {"source": "/media/clip.mp4"}),
    "media.video.inspect": ("media_content", {"analysis_id": "analysis-demo", "start_sec": 0, "end_sec": 1.5}),
    "wechat.article.read": ("web_article", {"url": "https://mp.weixin.qq.com/s/test"}),
    DEDUP: ("radar_state", {"item": {"title": "测试事件"}}),
    "radar.share.present": ("group_share", {"item": {"title": "测试条目"}}),
}


RADAR_EXAMPLE = CONFIG_DIR.parent / "docs" / "media-radar.capabilities.example.yaml"


def load_radar():
    return CapabilitiesConfig.model_validate(yaml.safe_load(RADAR_EXAMPLE.read_text(encoding="utf-8")))


def test_default_configuration_omits_optional_media_radar():
    assert not set(RADAR_INPUTS).intersection(cap.id for cap in load(CONFIG_DIR).capabilities.capabilities)


@pytest.fixture(scope="module")
def config_snapshot():
    snapshot = load(CONFIG_DIR)
    snapshot.capabilities.capabilities.extend(load_radar().capabilities)
    return snapshot


def radar_snapshot(snapshot):
    radar = [cap for cap in snapshot.capabilities.capabilities if cap.id in RADAR_INPUTS]
    return snapshot.model_copy(update={"capabilities": CapabilitiesConfig(capabilities=radar)})


@pytest.mark.parametrize("capability_id", RADAR_INPUTS)
def test_media_radar_declaration(config_snapshot, capability_id):
    label, required_args = RADAR_INPUTS[capability_id]
    capabilities = {cap.id: cap for cap in config_snapshot.capabilities.capabilities}
    cap = capabilities[capability_id]

    assert cap.transport == LOOPBACK
    assert cap.supports_status_query
    assert [item.info_class for item in cap.labels] == [label]
    assert cap.effect == ("write" if capability_id == DEDUP else "read")
    assert cap.gate == "free"

    Draft202012Validator.check_schema(cap.input_schema)
    Draft202012Validator.check_schema(cap.output_schema)
    inputs = Draft202012Validator(cap.input_schema)
    assert inputs.is_valid(required_args)
    for key in required_args:
        assert not inputs.is_valid({name: value for name, value in required_args.items() if name != key})
        assert not inputs.is_valid({**required_args, key: None})
    outputs = Draft202012Validator(cap.output_schema)
    assert outputs.is_valid({})
    assert not outputs.is_valid([])


def test_media_radar_declarations_pass_live_checks(config_snapshot):
    assert check_capabilities(radar_snapshot(config_snapshot), profile="live") == []


@pytest.mark.parametrize("capability_id,transport", [
    (DEDUP, Transport(type="http", endpoint="https://adapter.example.test")),
    (DEDUP, Transport(type="http", endpoint="http://127.0.0.1:18891")),
    (DEDUP, Transport(type="mcp", endpoint=LOOPBACK.endpoint)),
    ("example.write", LOOPBACK),
])
def test_live_accepts_other_real_free_write_transports(config_snapshot, capability_id, transport):
    live = radar_snapshot(config_snapshot).model_copy(deep=True)
    dedup = next(cap for cap in live.capabilities.capabilities if cap.id == DEDUP)
    dedup.id = capability_id
    dedup.transport = transport
    assert check_capabilities(live, profile="live") == []


def test_media_radar_transport_can_switch_all_five_capabilities_to_uds(tmp_path):
    config_dir = tmp_path / "config"
    shutil.copytree(CONFIG_DIR, config_dir)
    path = config_dir / "capabilities.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw["capabilities"].extend(yaml.safe_load(RADAR_EXAMPLE.read_text(encoding="utf-8"))["capabilities"])
    anchor = next(cap for cap in raw["capabilities"] if cap["id"] == "media.video.analyze")
    socket = "/run/user/1000/hypo-media-radar/service.sock"
    anchor["transport"]["unix_socket"] = socket
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    snapshot = load(config_dir)
    live = radar_snapshot(snapshot)
    radar = {cap.id: cap.transport for cap in live.capabilities.capabilities}
    uds = Transport(type="http", endpoint=LOOPBACK.endpoint, unix_socket=socket)
    assert radar == dict.fromkeys(RADAR_INPUTS, uds)
    assert all(cap.transport.type == "fixture" for cap in snapshot.capabilities.capabilities if cap.id not in radar)
    assert check_capabilities(live, profile="live") == []


@pytest.mark.parametrize("record_if_unique,dry_run", [
    (None, False),
    (True, False),
    (False, False),
    (True, True),
])
async def test_dedup_tool_call_runs_without_ask(ctx, active_delivery, record_if_unique, dry_run):
    ctx.config.current.capabilities.capabilities.extend(load_radar().capabilities)
    node, delivery = active_delivery
    ctx.config.current.gate.dry_run = dry_run
    args = {"item": {"title": "测试事件"}}
    if record_if_unique is not None:
        args["record_if_unique"] = record_if_unique
    requests = []
    payload = {"action": "keep", "event_id": "radar-demo"}

    def handle(request):
        assert request.method == "POST"
        assert str(request.url) == LOOPBACK.endpoint + "/call"
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=payload)

    invocation = ToolInvocation(
        dlv_id=delivery.id, tool_call_id="dedup", name="capability.call",
        arguments={"capability_id": DEDUP, "args": args},
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        ctx.capability.transports["http"].http = client
        result = await ctx.tools.invoke(node.id, invocation)

    assert result["status"] == "ok"
    (call,) = ctx.store.cap_calls.list()
    assert call.status == "ok"
    assert not ctx.store.asks.list()
    if dry_run:
        assert requests == []
        assert call.result == {"dry_run": True}
    else:
        assert requests == [{"capability_id": DEDUP, "cap_id": call.id, "args": args}]
        assert call.result == payload
