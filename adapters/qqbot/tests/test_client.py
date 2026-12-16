import asyncio
import json

import httpx
import pytest
from pydantic import SecretStr

from adapters.qqbot.client import QQBotClient, QQBotError
from adapters.qqbot.config import QQBotBinding, load_credentials

from .conftest import ACCESS, APP_ID, SECRET


async def test_token_cache_expiry_lock_and_rest_methods():
    now = [1000.0]
    requests = []
    auth_count = 0

    async def handler(request):
        nonlocal auth_count
        requests.append(request.url.path)
        if request.url.path == "/app/getAppAccessToken":
            assert request.url.host == "bots.qq.com"
            assert json.loads(request.content) == {"appId": APP_ID, "clientSecret": SECRET}
            assert "Authorization" not in request.headers
            await asyncio.sleep(0)
            auth_count += 1
            return httpx.Response(200, json={"access_token": f"{ACCESS}-{auth_count}", "expires_in": "100"})
        assert request.url.host == "qq.example"
        assert request.headers["Authorization"] == f"QQBot {ACCESS}-{auth_count}"
        if request.url.path == "/gateway":
            return httpx.Response(200, json={"url": "wss://gateway.example/ws"})
        return httpx.Response(200, json={"ok": True})

    client = QQBotClient(APP_ID, SecretStr(SECRET), api_base="https://qq.example",
                         transport=httpx.MockTransport(handler), clock=lambda: now[0])
    try:
        assert await asyncio.gather(*(client.access_token() for _ in range(4))) == [ACCESS + "-1"] * 4
        assert await client.get_gateway() == "wss://gateway.example/ws"
        now[0] += 79
        assert await client.get_me() == {"ok": True}
        now[0] += 1
        assert await client.get_group_bot_state("group-a") == {"ok": True}
        assert await client.get_group_info("group-a") == {"ok": True}
    finally:
        await client.aclose()
    assert requests == [
        "/app/getAppAccessToken", "/gateway", "/users/@me",
        "/app/getAppAccessToken", "/v2/groups/group-a/bot_state", "/v2/groups/group-a/info",
    ]


async def test_unauthorized_refreshes_token_once():
    calls = []

    def handler(request):
        if request.url.path.startswith("/app/"):
            token = f"{ACCESS}-{len(calls)}"
            calls.append("token")
            return httpx.Response(200, json={"access_token": token, "expires_in": 500})
        calls.append(request.headers["Authorization"])
        if request.headers["Authorization"] == f"QQBot {ACCESS}-0":
            return httpx.Response(401, json={"message": "expired access token"})
        return httpx.Response(200, json={"id": "ok"})

    client = QQBotClient(APP_ID, SecretStr(SECRET), transport=httpx.MockTransport(handler))
    try:
        assert (await client.send_message("direct", "user-a", {"msg_type": 0, "content": "test"})).message_id == "ok"
    finally:
        await client.aclose()
    assert calls == ["token", f"QQBot {ACCESS}-0", "token", f"QQBot {ACCESS}-2"]


async def test_background_refreshes_without_a_rest_call():
    calls = 0
    refreshed = asyncio.Event()

    def handler(request):
        nonlocal calls
        assert request.url.path == "/app/getAppAccessToken"
        calls += 1
        if calls == 2:
            refreshed.set()
        return httpx.Response(200, json={"access_token": f"{ACCESS}-{calls}", "expires_in": 1})

    client = QQBotClient(APP_ID, SecretStr(SECRET), transport=httpx.MockTransport(handler))
    task = asyncio.create_task(client.run_token_refresh())
    try:
        await asyncio.wait_for(refreshed.wait(), timeout=5)
        assert await client.access_token() == f"{ACCESS}-2"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await client.aclose()
    assert calls == 2


async def test_upstream_error_does_not_echo_credentials(caplog):
    def handler(request):
        return httpx.Response(401, json={"message": SECRET, "access_token": ACCESS})

    client = QQBotClient(APP_ID, SecretStr(SECRET), transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(QQBotError) as failure:
            await client.get_gateway()
    finally:
        await client.aclose()
    exposed = str(failure.value) + str(failure.value.error.model_dump()) + caplog.text
    assert SECRET not in exposed
    assert ACCESS not in exposed


def test_dotenv_and_explicit_env_precedence(monkeypatch, tmp_path):
    monkeypatch.delenv("QQ_APP_ID", raising=False)
    monkeypatch.delenv("QQ_CLIENT_SECRET", raising=False)
    (tmp_path / "creds.env").write_text(f'export QQ_APP_ID="{APP_ID}" # mock\nQQ_CLIENT_SECRET={SECRET}\n')
    binding = QQBotBinding(credentials_env_file="creds.env")
    app_id, secret = load_credentials(binding, tmp_path / "qqbot.yaml")
    assert app_id == APP_ID
    assert secret.get_secret_value() == SECRET
    assert SECRET not in repr(secret)
    monkeypatch.setenv("QQ_APP_ID", "12345")
    assert load_credentials(binding, tmp_path / "qqbot.yaml")[0] == "12345"
