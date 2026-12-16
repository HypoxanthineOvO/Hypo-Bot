import logging
import httpx
import pytest
from pydantic import ValidationError
from adapters.wechat import create_app
from adapters.wechat.config import WechatConfig, resolve_token
from adapters.wechat.source import HypoWechatSource, ReadOnlyTransport, redact
from hypo_agent.schema import AgentError
from .conftest import client, write_config
from .fake_hypo_wechat import TOKEN, free_port, local_message

SEND = {"snd_id": "snd_01TEST", "place_id": "wxid_friend0000000003",
        "content": [{"type": "text", "text": "不该发出去"}]}
CHANNELS = [("wechat_owner", "core-owner"), ("wechat", "core-assistant")]


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides", [
    {}, {"start_from": "beginning"}, {"send_enabled": False}, {"page_limit": 1},
], ids=["default", "beginning", "explicit-false", "small-page"])
async def test_send_is_refused_and_never_reaches_hypo_wechat(fake, make_adapter, overrides):
    fake.state.add_event("wechat-local", local_message(1, "wxid_f", "wxid_f", "在吗"))
    app, core = make_adapter(fake.url, **overrides)
    async with app.router.lifespan_context(app):
        await app.state.adapter.step()
        for channel_id, token in CHANNELS:
            async with client(app, token) as c:
                caps = (await c.get(f"/{channel_id}/v1/capabilities")).json()
                assert caps["read_only"] is True and caps["can_send"] is False
                assert caps["can_send_file"] is False and caps["can_send_voice"] is False
                for _ in range(2):
                    response = await c.post(f"/{channel_id}/v1/send", json=SEND)
                    assert response.status_code == 403
                    assert response.json()["code"] == "forbidden" and "read_only" in response.json()["message"]
                status = (await c.get(f"/{channel_id}/v1/send/snd_01TEST")).json()
                assert status == {"state": "not_seen", "channel_message_id": None}
        assert app.state.adapter.store.outbox("wechat_owner") == []
    assert fake.writes() == []
    assert {method for method, _, _ in fake.state.requests} == {"GET"}


def test_send_enabled_true_is_rejected_by_config():
    with pytest.raises(ValidationError):
        WechatConfig.model_validate({"send_enabled": True, "channels": []})
    with pytest.raises(ValidationError):
        WechatConfig.model_validate({"send_enabled": "true", "channels": []})


@pytest.mark.asyncio
async def test_forced_send_enabled_still_sends_nothing(fake, make_adapter):
    """绕过校验强行打开开关，也没有任何发送路径。"""
    app, _ = make_adapter(fake.url)
    app.state.adapter.config.__dict__["send_enabled"] = True
    async with client(app, "core-assistant") as c:
        assert (await c.post("/wechat/v1/send", json=SEND)).status_code == 403
        assert (await c.get("/wechat/v1/capabilities")).json()["read_only"] is True
    assert fake.writes() == []


@pytest.mark.asyncio
async def test_transport_blocks_writes_before_network(fake):
    source = HypoWechatSource(fake.url, TOKEN)
    for method, path in [("POST", "/v1/accounts/wechat/send-tasks"), ("POST", "/v1/consumers/a/ack"),
                         ("GET", "/v1/send-tasks/t1"), ("DELETE", "/v1/webhooks/a"),
                         ("POST", "/v1/accounts/wechat/resolve-target/other")]:
        with pytest.raises(AgentError):
            await source.http.request(method, path)
    assert source.transport.blocked == 5
    assert fake.state.requests == []
    assert (await source.resolve_target("wechat-local", "小林"))["status"] == "not_found"
    assert fake.state.requests == [("POST", "/v1/accounts/wechat-local/resolve-target", "")]
    await source.aclose()


@pytest.mark.asyncio
async def test_core_token_is_checked(fake, make_adapter):
    app, _ = make_adapter(fake.url)
    async with client(app, "core-owner") as c:
        assert (await c.get("/wechat/v1/health")).status_code == 401
        assert (await c.get("/sim_qq/v1/health")).status_code == 404   # 只挂两个微信渠道


@pytest.mark.asyncio
async def test_health_reports_reality(fake, make_adapter, tmp_path):
    app, _ = make_adapter(fake.url)
    adapter = app.state.adapter
    async with client(app, "core-owner") as c:
        assert (await c.get("/wechat_owner/v1/health")).json()["ok"] is False   # 还没联系上
        await adapter.step()
        assert (await c.get("/wechat_owner/v1/health")).json()["ok"] is True
        fake.state.states["wechat-local"] = {"state": "error", "code": "SOURCE_UNAVAILABLE"}
        await adapter.step()
        assert (await c.get("/wechat_owner/v1/health")).json()["ok"] is False
    async with client(app, "core-assistant") as c:
        assert (await c.get("/wechat/v1/health")).json()["ok"] is True


@pytest.mark.asyncio
async def test_unreachable_service_is_unhealthy(make_adapter, tmp_path):
    app, _ = make_adapter(f"http://127.0.0.1:{free_port()}")
    await app.state.adapter.step()
    assert app.state.adapter.last_error == "unreachable"
    async with client(app, "core-owner") as c:
        assert (await c.get("/wechat_owner/v1/health")).json() == {
            "ok": False, "last_received_at": None, "last_sent_at": None}


@pytest.mark.asyncio
async def test_missing_token_is_unhealthy(fake, make_adapter, tmp_path):
    app, _ = make_adapter(fake.url, token_file=str(tmp_path / "missing"),
                          client_config=str(tmp_path / "none.toml"))
    await app.state.adapter.step()
    assert app.state.adapter.health("wechat_owner").ok is False


@pytest.mark.parametrize(("account", "issue"), [
    ({"state": "auth_required"}, "auth_required"),
    ({"state": "live", "code": "auth_required"}, "auth_required"),
    ({"state": "disconnected"}, "disconnected"),
    ({"state": "live", "tunnel": {"state": "disconnected"}}, "tunnel_disconnected"),
    ({"state": "live", "tunnel": {"state": "disabled"}}, None),
])
async def test_health_reflects_login_and_tunnel_states(fake, make_adapter, account, issue):
    app, _ = make_adapter(fake.url)
    fake.state.states["wechat-local"] = account
    await app.state.adapter.step()
    async with client(app, "core-owner") as http:
        health = await http.get("/wechat_owner/v1/health")
        detail = await http.get("/wechat_owner/v1/health/detail")
    assert health.json()["ok"] is (issue is None)
    assert detail.json()["last_error"] == issue
    assert app.state.adapter.health("wechat").ok is True


async def test_wechat_loopback_survives_invalid_environment_proxy(fake, make_adapter, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    app, _ = make_adapter(fake.url)
    adapter = app.state.adapter
    await adapter.step()
    assert adapter.health("wechat_owner").ok
    assert adapter.source.http.trust_env is False


async def test_wechat_default_core_client_bypasses_environment_proxy(tmp_path):
    config_dir, config = write_config(tmp_path, "http://127.0.0.1:1")
    app = create_app(config_dir=config_dir, data_dir=tmp_path / "data", wechat_config=config, run_loop=False, env={})
    async with app.router.lifespan_context(app):
        assert app.state.adapter.pusher.http.trust_env is False


def test_token_resolution_follows_hypo_wechat_order(tmp_path):
    file_a, file_b, client_file = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    file_a.write_text("from-config\n"); file_b.write_text("from-env-file"); client_file.write_text("from-client")
    toml = tmp_path / "client.toml"
    toml.write_text(f'url = "http://127.0.0.1:6180"\ntoken_file = "{client_file}"\n')
    base = {"channels": [], "client_config": str(toml)}
    env = {"HYPO_WECHAT_TOKEN_FILE": str(file_b), "HYPO_WECHAT_TOKEN": "from-env"}
    assert resolve_token(WechatConfig.model_validate(base | {"token_file": str(file_a)}), env) == "from-config"
    assert resolve_token(WechatConfig.model_validate(base), env) == "from-env-file"
    assert resolve_token(WechatConfig.model_validate(base), {"HYPO_WECHAT_TOKEN": "from-env"}) == "from-env"
    assert resolve_token(WechatConfig.model_validate(base), {}) == "from-client"
    with pytest.raises(ValidationError):
        WechatConfig.model_validate(base | {"token": "inline"})            # 不接受把令牌写进配置


@pytest.mark.asyncio
async def test_token_never_logged(fake, make_adapter, caplog):
    caplog.set_level(logging.DEBUG)
    app, _ = make_adapter(fake.url)
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING
    adapter = app.state.adapter
    await adapter.step()
    fake.stop()
    await adapter.step()
    logging.getLogger("httpx").warning("GET %s", httpx.URL(fake.url + f"/v1/events?token={TOKEN}"))
    logging.getLogger("adapters.wechat").warning("Authorization: Bearer %s", TOKEN)
    assert TOKEN not in caplog.text
    assert "token=***" in caplog.text or "token=[REDACTED]" in caplog.text


def test_redact():
    assert redact("http://h/v1/x?after=1&token=abc&api_key=k") == "http://h/v1/x?after=1&token=***&api_key=***"
    assert redact("Authorization: Bearer abc.def") == "Authorization: Bearer ***"
