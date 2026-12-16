from contextlib import asynccontextmanager
from datetime import datetime
from ipaddress import ip_address

import httpx
import pytest
import yaml

from adapters.qqbot import create_app
from hypo_agent.schema import EventsRequest

TOKEN = "fake-core-channel-token"
APP_ID = "99999999"
SECRET = "fake-qq-client-secret"
ACCESS = "fake-qq-access-token"


def token_response():
    return httpx.Response(200, json={"access_token": ACCESS, "expires_in": 3600})


@pytest.fixture
def application(tmp_path, monkeypatch):
    monkeypatch.setenv("QQ_APP_ID", APP_ID)
    monkeypatch.setenv("QQ_CLIENT_SECRET", SECRET)

    async def resolve(_host):
        return [ip_address("1.1.1.1")]

    monkeypatch.setattr("adapters.qqbot.service._attachment_addresses", resolve)

    @asynccontextmanager
    async def run(handler=None, *, options=None, binding=None, enabled=True, core_hook=None):
        config_path = tmp_path / "qqbot.yaml"
        (tmp_path / "files").mkdir(exist_ok=True)
        config_path.write_text(yaml.safe_dump({
            "core_files_dir": str(tmp_path / "files"),
            "channels": [{
                "allowed_groups": ["group-a"], "allowed_users": ["user-a"],
                "group_trigger_prefixes": ["!ask"], "bot_member_openids": ["member-bot"],
                **(binding or {}),
            }],
            **(options or {}),
        }))
        (tmp_path / "channels.yaml").write_text(yaml.safe_dump({
            "channels": [{
                "id": "qq", "token": TOKEN, "seen_from": "assistant", "enabled": enabled,
                "self_account": "configured-bot", "endpoint": "http://adapter/qq",
            }],
        }))

        def qq(request):
            if request.url.path == "/app/getAppAccessToken" and request.url.host == "bots.qq.com":
                return token_response()
            if handler is not None:
                return handler(request)
            raise AssertionError(f"unexpected mock request: {request.method} {request.url.path}")

        events = []

        def core(request):
            assert request.url.path == "/v1/channels/qq/events"
            assert request.headers["authorization"] == f"Bearer {TOKEN}"
            batch = EventsRequest.model_validate_json(request.content).events
            events.extend(batch)
            if core_hook:
                return core_hook(batch)
            return httpx.Response(200, json={"accepted": [event.dedup_key for event in batch]})

        app = create_app(tmp_path, tmp_path / "data", "http://core",
                         source_transport=httpx.MockTransport(qq),
                         core_http=httpx.AsyncClient(transport=httpx.MockTransport(core), trust_env=False),
                         run_loop=False)
        app.state.adapter.clock = lambda: datetime.fromisoformat("2026-10-31T08:00:01+08:00").timestamp()
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://adapter",
                headers={"Authorization": f"Bearer {TOKEN}"},
            ) as api:
                yield api, app.state.adapter, events
    return run


@pytest.fixture
def group_message():
    return {
        "id": "msg-a", "group_openid": "group-a", "group_name": "测试群",
        "timestamp": "2026-10-31T08:00:00+08:00",
        "content": "你好", "author": {"member_openid": "member-a", "username": "成员甲"},
        "message_scene": {"ext": ["ignored", "msg_idx=123456"]},
    }


def send_body(*content, snd_id="snd-1", place="group-a", **kwargs):
    return {"snd_id": snd_id, "place_id": place, "content": list(content), **kwargs}


def text_part(text):
    return {"type": "text", "text": text}
