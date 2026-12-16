import logging
import httpx
import pytest
from pydantic import ValidationError
from adapters.qq import create_app
from adapters.qq.config import QQConfig, resolve_token, resolve_url
from adapters.qq.source import HypoQQSource, redact
from hypo_agent.schema import AgentError
from .conftest import client, write_config
from .fake_hypo_qq import TOKEN, free_port, qq_message

SEND = {"snd_id": "snd_01TEST", "place_id": "qq_friend_stable_0003",
        "content": [{"type": "text", "text": "不该发出去"}]}
CHANNELS = [("qq_owner", "core-owner"), ("qq", "core-assistant")]


async def test_qq_default_loopback_clients_bypass_environment_proxy(tmp_path):
    config_dir, config = write_config(tmp_path, "http://127.0.0.1:1")
    app = create_app(config_dir=config_dir, data_dir=tmp_path / "data", qq_config=config, run_loop=False, env={})
    async with app.router.lifespan_context(app):
        adapter = app.state.adapter
        assert adapter.pusher.http.trust_env is False and adapter.source.http.trust_env is False


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides", [
    {}, {"start_from": "beginning"}, {"send_enabled": False}, {"page_limit": 1},
], ids=["default", "beginning", "explicit-false", "small-page"])
async def test_send_is_refused_and_never_reaches_hypo_qq(fake, make_adapter, overrides):
    fake.state.add_event("qq-local", qq_message(1, "qq_friend_stable_0003", "qq_friend_stable_0003", "在吗"))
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
        assert app.state.adapter.store.outbox("qq_owner") == []
    assert fake.writes() == []
    assert {method for method, _, _ in fake.state.requests} == {"GET"}


def test_send_enabled_true_is_rejected_by_config():
    with pytest.raises(ValidationError):
        QQConfig.model_validate({"send_enabled": True, "channels": []})
    with pytest.raises(ValidationError):
        QQConfig.model_validate({"send_enabled": "true", "channels": []})


@pytest.mark.parametrize("url", ["http://127.0.0.1:6280/", "http://127.8.9.10:6280",
                                 "http://[::1]:6280", "https://LOCALHOST:6280"])
def test_loopback_urls_are_accepted(url):
    config = QQConfig.model_validate({"url": url, "channels": []})
    assert resolve_url(config, {}) == url.rstrip("/")


@pytest.mark.parametrize("url", ["http://192.168.1.2", "http://example.invalid", "http://[::2]",
                                 "http://localhost.example.invalid", "http://127.0.0.1@example.invalid",
                                 "http://128.0.0.1", "http://[::ffff:127.0.0.1]", "//localhost"])
def test_non_loopback_url_rejected_across_config_sources(url, tmp_path):
    with pytest.raises(ValidationError, match="回环地址"):
        QQConfig.model_validate({"url": url, "channels": []})
    client_config = tmp_path / "client.toml"
    client_config.write_text(f'url = "{url}"\n')
    config = QQConfig.model_validate({"channels": [], "client_config": str(client_config)})
    with pytest.raises(ValueError, match="回环地址"):
        resolve_url(config, {"HYPO_QQ_URL": url})
    with pytest.raises(ValueError, match="回环地址"):
        resolve_url(config, {})
    with pytest.raises(ValueError, match="回环地址"):
        HypoQQSource(url, None)


@pytest.mark.asyncio
async def test_transport_blocks_absolute_non_loopback_request(fake):
    source = HypoQQSource(fake.url, TOKEN)
    try:
        with pytest.raises(AgentError, match="回环地址"):
            await source.get("http://example.invalid/v1/health")
        assert source.transport.blocked == 1
        assert fake.state.requests == []
    finally:
        await source.aclose()


@pytest.mark.asyncio
async def test_forced_send_enabled_still_sends_nothing(fake, make_adapter):
    """绕过校验强行打开开关，也没有任何发送路径。"""
    app, _ = make_adapter(fake.url)
    app.state.adapter.config.__dict__["send_enabled"] = True
    async with client(app, "core-assistant") as c:
        assert (await c.post("/qq/v1/send", json=SEND)).status_code == 403
        assert (await c.get("/qq/v1/capabilities")).json()["read_only"] is True
    assert fake.writes() == []


@pytest.mark.asyncio
async def test_transport_blocks_writes_before_network(fake):
    source = HypoQQSource(fake.url, TOKEN)
    for method, path in [("POST", "/v1/accounts/qq-local/send-tasks"), ("POST", "/v1/consumers/a/ack"),
                         ("GET", "/v1/send-tasks/t1"), ("DELETE", "/v1/webhooks/a"),
                         ("POST", "/v1/accounts/qq-local/resolve-target/other")]:
        with pytest.raises(AgentError):
            await source.http.request(method, path)
    assert source.transport.blocked == 5
    assert fake.state.requests == []
    await source.aclose()


@pytest.mark.asyncio
async def test_core_token_is_checked(fake, make_adapter):
    app, _ = make_adapter(fake.url)
    async with client(app, "core-owner") as c:
        assert (await c.get("/qq/v1/health")).status_code == 401
        assert (await c.get("/sim_wechat/v1/health")).status_code == 404   # 只挂两个 QQ 渠道


@pytest.mark.asyncio
async def test_health_reports_reality(fake, make_adapter, tmp_path):
    app, _ = make_adapter(fake.url)
    adapter = app.state.adapter
    async with client(app, "core-owner") as c:
        assert (await c.get("/qq_owner/v1/health")).json()["ok"] is False   # 还没联系上
        await adapter.step()
        assert (await c.get("/qq_owner/v1/health")).json()["ok"] is True
        fake.state.states["qq-local"] = {"state": "error", "code": "SOURCE_UNAVAILABLE"}
        await adapter.step()
        assert (await c.get("/qq_owner/v1/health")).json()["ok"] is False
    async with client(app, "core-assistant") as c:
        assert (await c.get("/qq/v1/health")).json()["ok"] is True


@pytest.mark.asyncio
async def test_unreachable_service_is_unhealthy(make_adapter, tmp_path):
    app, _ = make_adapter(f"http://127.0.0.1:{free_port()}")
    await app.state.adapter.step()
    assert app.state.adapter.last_error == "unreachable"
    async with client(app, "core-owner") as c:
        assert (await c.get("/qq_owner/v1/health")).json() == {
            "ok": False, "last_received_at": None, "last_sent_at": None}


@pytest.mark.asyncio
async def test_missing_token_is_unhealthy(fake, make_adapter, tmp_path):
    app, _ = make_adapter(fake.url, token_file=str(tmp_path / "missing"),
                          client_config=str(tmp_path / "none.toml"))
    await app.state.adapter.step()
    assert app.state.adapter.health("qq_owner").ok is False


def test_token_resolution_follows_hypo_qq_order(tmp_path):
    file_a, file_b, client_file = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    file_a.write_text("from-config\n"); file_b.write_text("from-env-file"); client_file.write_text("from-client")
    toml = tmp_path / "client.toml"
    toml.write_text(f'url = "http://127.0.0.1:6280"\ntoken_file = "{client_file}"\n')
    base = {"channels": [], "client_config": str(toml)}
    env = {"HYPO_QQ_TOKEN_FILE": str(file_b), "HYPO_QQ_TOKEN": "from-env"}
    assert resolve_token(QQConfig.model_validate(base | {"token_file": str(file_a)}), env) == "from-config"
    assert resolve_token(QQConfig.model_validate(base), env) == "from-env-file"
    assert resolve_token(QQConfig.model_validate(base), {"HYPO_QQ_TOKEN": "from-env"}) == "from-env"
    assert resolve_token(QQConfig.model_validate(base), {}) == "from-client"
    with pytest.raises(ValidationError):
        QQConfig.model_validate(base | {"token": "inline"})            # 不接受把令牌写进配置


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
    logging.getLogger("adapters.qq").warning("Authorization: Bearer %s", TOKEN)
    assert TOKEN not in caplog.text
    assert "token=***" in caplog.text or "token=[REDACTED]" in caplog.text


def test_redact():
    assert redact("http://h/v1/x?after=1&token=abc&api_key=k") == "http://h/v1/x?after=1&token=***&api_key=***"
    assert redact("token=[REDACTED]") == "token=[REDACTED]"
    assert redact("Authorization: Bearer abc.def") == "Authorization: Bearer ***"


async def test_only_exact_read_only_target_resolution_is_allowed(fake):
    source = HypoQQSource(fake.url, TOKEN)
    try:
        result = await source.query("qq-local", "resolve-target", name="群友")
        assert result["status"] == "not_found"
        assert fake.state.requests == [("POST", "/v1/accounts/qq-local/resolve-target", "")]
        assert not fake.writes()
        with pytest.raises(AgentError):
            await source.http.delete("/v1/accounts/qq-local/resolve-target")
    finally:
        await source.aclose()
