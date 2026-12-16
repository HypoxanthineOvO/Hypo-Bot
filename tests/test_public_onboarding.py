from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
import tarfile
from threading import Thread
import time

import httpx
import pytest
import yaml

from hypo_agent.brand import CONFIG_FILENAME
from hypo_agent.config import ConfigLoadError, load
from hypo_agent.config.models import Channel
from hypo_agent.core import create_app
from hypo_agent.schema import CapabilityListArgs
from hypo_agent.stack import alive, State

ROOT = Path(__file__).resolve().parents[1]


@asynccontextmanager
async def public_client(profile, data):
    app = create_app(profile, data)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18420") as http:
            yield app, http


def execute(*args, cwd, check=True):
    return subprocess.run([sys.executable, "-m", "hypo_agent.cli", *map(str, args)], cwd=cwd,
                          capture_output=True, text=True, check=check, timeout=45)


@pytest.fixture
def free_ports():
    with socket.socket() as core, socket.socket() as sim:
        for sock in (core, sim):
            sock.bind(("127.0.0.1", 0))
        return core.getsockname()[1], sim.getsockname()[1]


@pytest.mark.parametrize("seed_mode", ["missing", "empty", "manager"])
async def test_single_file_defaults_and_seed_fallback(tmp_path, monkeypatch, seed_mode):
    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / "prompts").mkdir()
    (profile / "prompts" / "identity.md").write_text("使用外部配置包中的提示词。", encoding="utf-8")
    (profile / CONFIG_FILENAME).write_text("""
runtime:
  console_token: "${TEST_CONSOLE_TOKEN}"
  port: "${TEST_CORE_PORT:-18420}"
  prompts_dir: prompts
  seed_dir: seed
  fixtures_dir: fixtures
  console_dist_dir: build
judges:
  fixture: fixtures/judge.yaml
""", encoding="utf-8")
    if seed_mode != "missing":
        (profile / "seed").mkdir()
    if seed_mode == "manager":
        (profile / "seed" / "nodes.yaml").write_text(
            "nodes: [{id: nd_test_manager, kind: manager, name: 示例事项, scope: 跟进待办}]\n", encoding="utf-8"
        )
    monkeypatch.setenv("TEST_CONSOLE_TOKEN", "synthetic: not-YAML")
    monkeypatch.delenv("TEST_CORE_PORT", raising=False)
    monkeypatch.chdir(tmp_path)
    snapshot = load(profile)
    assert snapshot.runtime.console_token == "synthetic: not-YAML"
    assert snapshot.runtime.port == 18420
    assert snapshot.runtime.seed_dir == str(profile / "seed")
    assert snapshot.runtime.fixtures_dir == str(profile / "fixtures")
    assert snapshot.runtime.prompts_dir == str(profile / "prompts")
    assert snapshot.runtime.console_dist_dir == str(profile / "build")
    assert snapshot.judges.fixture == str(profile / "fixtures" / "judge.yaml")
    assert snapshot.notify.info.channel_id == "console"
    assert snapshot.channels.channels == []
    assert not snapshot.adapters.sim.enabled
    assert snapshot.capabilities.capabilities == []

    async with public_client(profile, tmp_path / "data") as (app, client):
        ctx = app.state.ctx
        director = ctx.nodes.director()
        assert director.kind == "director"
        assert ctx.owner().accounts[0].channel_id == "console"
        assert "使用外部配置包中的提示词。" in ctx.nodes.bootstrap(director).instructions
        assert len(ctx.store.nodes.list()) == (2 if seed_mode == "manager" else 1)
        assert (await client.get("/health")).json() == {"ok": True}

    async with public_client(profile, tmp_path / "data") as (app, client):
        assert app.state.ctx.nodes.director().id == director.id


def test_doctor_names_missing_env_without_echoing_other_values(tmp_path, monkeypatch):
    monkeypatch.delenv("MISSING_PROFILE_TOKEN", raising=False)
    monkeypatch.setenv("SYNTHETIC_PROFILE_ENV", "ab-cd-not-for-diagnostics")
    (tmp_path / CONFIG_FILENAME).write_text(
        'runtime: {console_token: "${MISSING_PROFILE_TOKEN}", timezone: "${SYNTHETIC_PROFILE_ENV}"}\n',
        encoding="utf-8")
    with pytest.raises(ConfigLoadError, match="MISSING_PROFILE_TOKEN"):
        load(tmp_path)
    result = execute("doctor", "--profile", tmp_path, cwd=tmp_path, check=False)
    assert result.returncode == 1
    assert "MISSING_PROFILE_TOKEN" in result.stdout
    assert "ab-cd-not-for-diagnostics" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("name", "tiers", "scope"), [
        ("grad-student", {"teacher", "lenient_teacher", "normal"}, "组会"),
        ("undergrad", {"normal"}, "社团"),
        ("office-worker", {"boss", "client", "colleague", "normal"}, "日报"),
    ],
)
async def test_template_init_doctor_and_empty_database_start(tmp_path, monkeypatch, free_ports, name, tiers, scope):
    profile = tmp_path / "profile"
    monkeypatch.setenv("HYPO_CORE_PORT", str(free_ports[0]))
    monkeypatch.setenv("HYPO_SIM_PORT", str(free_ports[1]))
    execute("init", "--profile", profile, "--template", name, cwd=tmp_path)
    doctor = execute("doctor", "--profile", profile, cwd=tmp_path)
    assert "[FAIL]" not in doctor.stdout and "首次启动资料校验通过" in doctor.stdout
    async with public_client(profile, tmp_path / "data") as (app, client):
        ctx = app.state.ctx
        async def im_tools():
            result = await ctx.tools.dispatch(ctx.nodes.director(), None, "capability.list", CapabilityListArgs(), "")
            return {cap.id for cap in result.capabilities if cap.id.startswith(("wechat.", "qq.", "qqbot."))}

        assert not await im_tools()
        channels = ctx.config.current.channels.channels
        channels.extend(Channel(id=adapter, endpoint=f"http://localhost/{adapter}", token="fixture",
                                self_account="fixture", seen_from="owner", enabled=False)
                        for adapter in ("wechat", "qq", "qqbot"))
        assert not await im_tools()
        channels[-3].kind = "simulated"
        channels[-3].enabled = True
        assert not await im_tools()
        channels[-3].kind = "real"
        visible = await im_tools()
        assert {"wechat.search", "wechat.attachment.fetch"} <= visible
        assert not any(key.startswith(("wechat.contact_requests.", "qq.", "qqbot.")) for key in visible)
        channels[-3].seen_from = "assistant"
        channels[-2].enabled = True
        assert {"wechat.contact_requests.list", "qq.search", "qq.attachment.fetch"} <= await im_tools()
        assert "qqbot.status" not in await im_tools()
        channels[-1].seen_from = "assistant"
        channels[-1].enabled = True
        assert "qqbot.status" in await im_tools()
        assert set(ctx.config.current.routing.followup.tiers) == tiers
        assert scope in ctx.nodes.bootstrap(ctx.nodes.director()).instructions
        assert (await client.get("/health")).json() == {"ok": True}
    (profile / "keep.txt").write_text("保留", encoding="utf-8")
    original = (profile / CONFIG_FILENAME).read_text(encoding="utf-8")
    assert execute("init", "--profile", profile, cwd=tmp_path, check=False).returncode == 1
    assert (profile / CONFIG_FILENAME).read_text(encoding="utf-8") == original
    if name == "grad-student":
        (profile / "prompts" / "identity.md").write_text("要由 force 替换的测试文件。", encoding="utf-8")
        execute("init", "--profile", profile, "--force", cwd=tmp_path)
        assert "组会" in (profile / "prompts" / "identity.md").read_text(encoding="utf-8")
        assert (profile / "keep.txt").read_text(encoding="utf-8") == "保留"


def make_dist(profile):
    dist = profile / "web"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>console fixture</html>", encoding="utf-8")
    (dist / "assets" / "index.js").write_text("export const consoleReady = true;", encoding="utf-8")
    return dist


async def test_core_static_and_local_browser_api(tmp_path):
    make_dist(tmp_path)
    (tmp_path / CONFIG_FILENAME).write_text("runtime: {console_dist_dir: web, console_token: example}\n",
                                           encoding="utf-8")
    base = "http://127.0.0.1:18420"
    async with public_client(tmp_path, tmp_path / "data") as (_, client):
        assert "console fixture" in (await client.get("/")).text
        assert "console fixture" in (await client.get("/traces/open", headers={"Accept": "text/html"})).text
        assert (await client.get("/traces/open")).status_code == 404
        assert "consoleReady" in (await client.get("/assets/index.js")).text
        assert (await client.head("/assets/index.js")).status_code == 200
        assert (await client.get("/assets/missing.js")).status_code == 404
        assert (await client.get("/health")).json() == {"ok": True}
        for path in ("/api/no-such-route", "/v1/no-such-route", "/health/no-such-route", "/mcp/no-such-route"):
            result = await client.get(path, follow_redirects=False)
            assert result.status_code >= 400
            assert "console fixture" not in result.text
        assert (await client.get("/v1/console/traces")).status_code == 401
        assert (await client.get("/api/core/v1/console/traces")).status_code == 200
        assert (await client.get("/api/core/v1/console/traces", headers={"Host": "elsewhere.invalid"})).status_code == 403
        assert (await client.get("/api/core/v1/console/traces", headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
        assert (await client.get("/api/core/v1/admin/seed/export")).status_code == 404
        sensitive = "/api/core/v1/console/say"
        assert (await client.post(sensitive, json={"text": "demo"})).status_code == 403
        assert (await client.post(sensitive, json={"text": "demo"}, headers={"Origin": base})).status_code == 200


def test_stack_lifecycle_with_a_real_simulated_message(tmp_path, monkeypatch, free_ports):
    profile, data = tmp_path / "profile", tmp_path / "runtime-data"
    monkeypatch.setenv("HYPO_CORE_PORT", str(free_ports[0]))
    monkeypatch.setenv("HYPO_SIM_PORT", str(free_ports[1]))
    marker = "synthetic-value-for-redaction"
    monkeypatch.setenv("HYPO_CONSOLE_TOKEN", marker)
    execute("init", "--profile", profile, cwd=tmp_path)
    built_dist = (ROOT / "console_web" / "dist" / "index.html").is_file()
    if not built_dist:
        make_dist(profile)
        config = profile / CONFIG_FILENAME
        settings = yaml.safe_load(config.read_text(encoding="utf-8"))
        settings["runtime"]["console_dist_dir"] = "web"
        config.write_text(yaml.safe_dump(settings, allow_unicode=True), encoding="utf-8")

    def cli(command, *args, check=True):
        return execute(command, "--profile", profile, "--data-dir", data, *args, cwd=tmp_path, check=check)

    state_path = data / "run" / "stack.json"
    try:
        started = cli("up")
        assert "控制台" in started.stdout and "PID" in started.stdout
        state = State.model_validate_json(state_path.read_text(encoding="utf-8"))
        assert [process.name for process in state.processes] == ["core", "sim"]
        assert all(alive(process) for process in state.processes)
        assert marker not in state_path.read_text(encoding="utf-8")
        duplicate = cli("up", check=False)
        assert duplicate.returncode == 1 and "已有托管进程" in duplicate.stderr
        status = cli("status").stdout
        assert status.count("1/1 健康") == 2
        assert all(str(process.port) in status and str(process.pid) in status for process in state.processes)

        url = state.processes[0].url
        with httpx.Client(base_url=url, timeout=4, trust_env=False) as http:
            html = http.get("/").raise_for_status().text
            if built_dist:
                (asset,) = re.findall(r'src="(/assets/[^"]+\.js)"', html)
                assert http.get(asset).raise_for_status().content
            assert http.get("/health").json() == {"ok": True}
            assert http.get("/api/sim-channels").json() == {"channels": ["sim_wechat"]}
            endpoint = "/api/sim/sim_wechat/v1/simulate"
            presets = http.get(endpoint + "/presets").json()
            sent = http.post(endpoint, headers={"Origin": url}, json={
                "place": presets["places"][0], "sender": presets["senders"][0], "text": "请你记一下模拟事项",
            })
            assert len(sent.raise_for_status().json()["accepted"]) == 1
            for _ in range(30):
                traces = http.get("/api/core/v1/console/traces").raise_for_status().json()
                if "模拟事项" in json.dumps(traces, ensure_ascii=False):
                    break
                time.sleep(.1)
            else:
                pytest.fail(f"模拟消息未出现在控制台流水账。返回的字段为 {list(traces)}")

        (data / "logs" / "test.log").write_text(f"unlabelled {marker}\nAuthorization: Bearer demo-example\n",
                                                encoding="utf-8")
        assert marker not in cli("logs", "--tail", "1").stdout
        path = tmp_path / "support.tar.gz"
        cli("logs", "--bundle", path)
        with tarfile.open(path) as archive:
            items = set(archive.getnames())
            assert {"doctor.txt", "logs/core.process.log", "logs/sim.process.log", "logs/test.log"} <= items
            assert "首次启动资料校验通过" in archive.extractfile("doctor.txt").read().decode()
            log = archive.extractfile("logs/test.log").read().decode()
            assert marker not in log and "demo-example" not in log and "[REDACTED]" in log
    finally:
        cli("down")
    assert not state_path.exists()
    assert not any(alive(process) for process in state.processes)
    for process in state.processes:
        with socket.socket() as sock:
            sock.settimeout(.5)
            assert sock.connect_ex(("127.0.0.1", process.port)) != 0
    assert "没有托管进程" in cli("status").stdout


def test_demo_channel_scan(tmp_path):
    result = subprocess.run(
        [sys.executable, str(ROOT / "onboarding/scan_channels.py"), "--demo", "--out-dir", str(tmp_path)],
        check=True, capture_output=True, text=True, timeout=10,
    )
    markdown = (tmp_path / "contacts-and-groups.md").read_text(encoding="utf-8")
    assert "4 条名录" in result.stdout
    assert "关系 | 群定位 | 发言权限" in markdown
    assert "wxid_demo_contact" in markdown
    for name in ("G01", "G02", "P01", "P02"):
        assert f"| {name} |" in markdown
        assert f"![头像](avatars/{name}.png)" in markdown
        assert (tmp_path / "avatars" / f"{name}.png").read_bytes().startswith(b"\x89PNG")


def test_channel_scan_reads_paginated_source_and_keeps_missing_avatar(tmp_path, monkeypatch):
    requests = []
    prefix = "/v1/accounts/simulated-account"
    token = "synthetic-scan-token"
    replies = {
        "/v1/health": {"accounts": {"simulated-account": {"state": "live"}}},
        f"{prefix}/conversations?limit=200": {"items": [
            {"id": "internal-group", "sourceId": "class@chatroom", "title": "课题 | 小组",
             "avatarUrl": "/mock-image"},
        ], "nextCursor": "page2"},
        f"{prefix}/conversations?limit=200&cursor=page2": {"items": [
            {"id": "direct-chat", "kind": "direct"},
        ]},
        f"{prefix}/contacts?limit=200": {"items": [
            {"id": "internal-contact", "sourceId": "wxid_demo_person", "displayName": "示例同学",
             "avatarUrl": "/missing-image"},
        ]},
    }

    class ChannelHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            if self.headers.get("Authorization") != f"Bearer {token}":
                self.send_error(401)
                return
            if self.path == "/mock-image":
                content = b"\x89PNG\r\n\x1a\n"
            elif self.path in replies:
                content = json.dumps(replies[self.path]).encode()
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, *_args):
            pass

    monkeypatch.setenv("HYPO_WECHAT_TOKEN", token)
    monkeypatch.delenv("HYPO_WECHAT_TOKEN_FILE", raising=False)
    with ThreadingHTTPServer(("127.0.0.1", 0), ChannelHandler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            subprocess.run([sys.executable, str(ROOT / "onboarding/scan_channels.py"), "--wechat-url",
                            f"http://127.0.0.1:{server.server_port}", "--out-dir", str(tmp_path)],
                           check=True, capture_output=True, text=True, timeout=10)
        finally:
            server.shutdown()
            thread.join()
    markdown = (tmp_path / "contacts-and-groups.md").read_text(encoding="utf-8")
    assert "课题 &#124; 小组 | class@chatroom | ![头像](avatars/G01.png)" in markdown
    assert "wxid_demo_person | —" in markdown
    assert "direct-chat" not in markdown and token not in markdown
    assert f"{prefix}/conversations?limit=200&cursor=page2" in requests


def test_directory_normalizes_contacts_without_avatars(tmp_path):
    from onboarding.scan_channels import normalize, report

    rows = [
        normalize("wechat", "read", {"id": "other", "sourceId": "group@chatroom"}, False),
        normalize("wechat", "read", {"id": "gone", "metadata": {"deleted": True}}, False),
        normalize("wechat", "read", {"id": "contact", "displayName": "微信联系人"}, False),
        normalize("qq", "bot", {"id": "c2c:peer", "sourceId": "peer", "displayName": "QQ 联系人"}, False),
    ]
    assert rows[:2] == [None, None]
    path, missing = report(tmp_path, rows[2:], {}, demo=False, problems=0)
    assert missing == 2 and not (tmp_path / "avatars").exists()
    text = path.read_text(encoding="utf-8")
    assert "| P01 |" in text and "| P02 |" in text and "| peer | — |" in text
    assert "c2c:" not in text


def test_legacy_profile_and_new_filename_precedence(tmp_path):
    old = tmp_path / "hypo-agent.yaml"
    old.write_text("runtime: {port: 18455}\n", encoding="utf-8")
    assert load(tmp_path).runtime.port == 18455
    modern = tmp_path / CONFIG_FILENAME
    modern.write_text("runtime: {port: 18456}\n", encoding="utf-8")
    assert load(tmp_path).runtime.port == 18456
