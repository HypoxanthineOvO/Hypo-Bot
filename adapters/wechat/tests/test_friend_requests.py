import json
import sqlite3

import httpx
import pytest
import yaml

from adapters.wechat import create_app
from adapters.wechat.friend_requests import idempotency_key
from adapters.wechat.source import HypoWechatSender
from hypo_agent.schema import AgentError
from .conftest import client, write_config
from .fake_hypo_wechat import SEND_TOKEN


class Core:
    def __init__(self):
        self.events, self.notices, self.fail = [], [], False

    def handle(self, request):
        body = json.loads(request.content)
        if request.url.path.endswith("/friend-requests"):
            if self.fail:
                return httpx.Response(503, json={"code": "unavailable", "message": "x", "retryable": True})
            self.notices.append((request.url.path, request.headers.get("authorization"), body))
            return httpx.Response(200, json={"evt_id": f"evt_{len(self.notices)}"})
        self.events.extend(body["events"])
        return httpx.Response(200, json={"accepted": [e["dedup_key"] for e in body["events"]]})


def make_app(tmp_path, url, *, allow_send=True):
    config_dir, wechat_path = write_config(tmp_path, url)
    token_file = tmp_path / "send-token"
    token_file.write_text(SEND_TOKEN + "\n")
    data = yaml.safe_load(wechat_path.read_text())
    for binding in data["channels"]:
        if binding["channel_id"] == "wechat" and allow_send:
            binding.update(allow_send=True, send_token_file=str(token_file), send_allow_all=True)
    wechat_path.write_text(yaml.safe_dump(data, allow_unicode=True))
    core = Core()
    app = create_app(config_dir=config_dir, data_dir=tmp_path / "data", wechat_config=wechat_path,
                     core_url="http://core", core_http=httpx.AsyncClient(transport=httpx.MockTransport(core.handle)),
                     run_loop=False, env={})
    return app, core


async def run(app, steps=1):
    async with app.router.lifespan_context(app):
        for _ in range(steps):
            await app.state.adapter.step()


@pytest.mark.asyncio
async def test_incoming_actionable_request_notifies_core_once_per_version(fake, tmp_path):
    fake.state.add_contact_request("wechat", "req1", version="7")
    fake.state.add_friend_event("wechat", "req1")
    fake.state.add_friend_event("wechat", "req1")
    app, core = make_app(tmp_path, fake.url, )
    app.state.adapter.config.start_from = "beginning"
    async with app.router.lifespan_context(app):
        adapter = app.state.adapter
        await adapter.step()
        assert len(core.notices) == 1
        path, auth, body = core.notices[0]
        assert path == "/v1/channels/wechat/friend-requests"
        assert auth == "Bearer core-assistant"
        assert body["request_id"] == "req1" and body["version"] == "7"
        assert body["display_name"] == "张三" and body["message"] == "我是张三，请通过"
        assert core.events == []

        # 同一版本再来更新事件：不重复提醒；版本变化后再提醒一次。
        fake.state.add_friend_event("wechat", "req1")
        await adapter.step()
        assert len(core.notices) == 1
        fake.state.contact_requests[("wechat", "req1")]["version"] = "8"
        fake.state.add_friend_event("wechat", "req1")
        await adapter.step()
        assert [notice[2]["version"] for notice in core.notices] == ["7", "8"]


@pytest.mark.asyncio
async def test_non_incoming_or_non_actionable_requests_are_skipped(fake, tmp_path):
    fake.state.add_contact_request("wechat", "out1", direction="outgoing")
    fake.state.add_contact_request("wechat", "done1", actionable=False)
    fake.state.add_friend_event("wechat", "out1")
    fake.state.add_friend_event("wechat", "done1")
    app, core = make_app(tmp_path, fake.url)
    app.state.adapter.config.start_from = "beginning"
    await run(app)
    assert core.notices == []


@pytest.mark.asyncio
async def test_owner_readonly_and_non_sending_accounts_are_ignored(fake, tmp_path):
    fake.state.add_contact_request("wechat-local", "r1")
    fake.state.add_friend_event("wechat-local", "r1")
    fake.state.add_contact_request("wechat", "r2")
    fake.state.add_friend_event("wechat", "r2")
    app, core = make_app(tmp_path, fake.url, allow_send=False)
    app.state.adapter.config.start_from = "beginning"
    await run(app)
    assert core.notices == []
    assert not any("/contact-requests/" in path for _, path, _ in fake.state.requests)


@pytest.mark.asyncio
async def test_detail_failure_does_not_block_messages_and_is_retried(fake, tmp_path, caplog):
    from .fake_hypo_wechat import agent_message
    fake.state.contact_requests[("wechat", "req9")] = 503
    fake.state.add_friend_event("wechat", "req9")
    fake.state.add_event("wechat", agent_message(1, "wxid_friend", "wxid_friend", "你好"))
    app, core = make_app(tmp_path, fake.url)
    adapter = app.state.adapter
    adapter.config.start_from = "beginning"
    async with app.router.lifespan_context(app):
        await adapter.step()
        assert len(core.events) == 1, "普通消息照常送核心"
        assert core.notices == []
        assert "拉取好友申请详情失败" in caplog.text
        row = adapter.store.db.execute("SELECT attempts FROM wechat_friend_request_retry").fetchone()
        assert row == (1,)
        fake.state.add_contact_request("wechat", "req9", version="3")
        adapter.store.db.execute("UPDATE wechat_friend_request_retry SET next_at=0")
        await adapter.step()
        assert [notice[2]["request_id"] for notice in core.notices] == ["req9"]
        assert adapter.store.db.execute("SELECT COUNT(*) FROM wechat_friend_request_retry").fetchone() == (0,)


@pytest.mark.asyncio
async def test_retry_survives_notice_storage_failure(fake, tmp_path, monkeypatch):
    fake.state.contact_requests[("wechat", "req9")] = 503
    fake.state.add_friend_event("wechat", "req9")
    app, core = make_app(tmp_path, fake.url)
    adapter = app.state.adapter
    adapter.config.start_from = "beginning"
    async with app.router.lifespan_context(app):
        await adapter.step()
        fake.state.add_contact_request("wechat", "req9", version="3")
        adapter.store.db.execute("UPDATE wechat_friend_request_retry SET next_at=0")
        original = adapter.friend_requests.remember

        def fail(*args):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(adapter.friend_requests, "remember", fail)
        await adapter.step()
        assert adapter.store.db.execute("SELECT COUNT(*) FROM wechat_friend_request_retry").fetchone() == (1,)
        assert not core.notices
        monkeypatch.setattr(adapter.friend_requests, "remember", original)
        await adapter.step()
        await adapter.step()
        assert [notice[2]["request_id"] for notice in core.notices] == ["req9"]
        assert adapter.store.db.execute("SELECT COUNT(*) FROM wechat_friend_request_retry").fetchone() == (0,)


@pytest.mark.asyncio
async def test_core_failure_keeps_notice_for_next_round(fake, tmp_path):
    fake.state.add_contact_request("wechat", "req1")
    fake.state.add_friend_event("wechat", "req1")
    app, core = make_app(tmp_path, fake.url)
    adapter = app.state.adapter
    adapter.config.start_from = "beginning"
    core.fail = True
    async with app.router.lifespan_context(app):
        await adapter.step()
        assert core.notices == []
        core.fail = False
        await adapter.step()
        assert len(core.notices) == 1
        await adapter.step()
        assert len(core.notices) == 1


@pytest.mark.asyncio
async def test_routes_forward_list_detail_and_accept(fake, tmp_path):
    fake.state.add_contact_request("wechat", "req1", version="5")
    app, _ = make_app(tmp_path, fake.url)
    async with app.router.lifespan_context(app):
        await app.state.adapter.refresh_health()
        async with client(app, "core-assistant") as http:
            listed = await http.get("/wechat/v1/contact-requests")
            assert listed.status_code == 200
            assert [item["id"] for item in listed.json()["items"]] == ["req1"]
            detail = await http.get("/wechat/v1/contact-requests/req1")
            assert detail.json()["item"]["version"] == "5"

            missing = await http.post("/wechat/v1/contact-requests/req1/accept", json={})
            assert missing.status_code == 400
            stale = await http.post("/wechat/v1/contact-requests/req1/accept", json={"expectedVersion": "4"})
            assert stale.status_code == 409
            assert stale.json()["code"] == "duplicate"
            assert "重新查看" in stale.json()["message"]

            accepted = await http.post("/wechat/v1/contact-requests/req1/accept", json={"expectedVersion": "5"})
            assert accepted.status_code == 202
            assert accepted.json()["operation"]["state"] == "succeeded"
            assert accepted.json()["final"] is True
            again = await http.post("/wechat/v1/contact-requests/req1/accept", json={"expectedVersion": "5"})
            assert again.status_code == 202

        keys = {call["idempotency_key"] for call in fake.state.contact_accepts if call["expectedVersion"] == "5"}
        assert keys == {idempotency_key("wechat", "req1", "5")}, "同一申请同一版本的幂等键稳定"
        assert all(call["account"] == "wechat" for call in fake.state.contact_accepts)

        async with client(app, "wrong") as http:
            assert (await http.get("/wechat/v1/contact-requests")).status_code == 401


@pytest.mark.asyncio
async def test_not_actionable_maps_to_invalid_request_and_owner_channel_is_refused(fake, tmp_path):
    fake.state.add_contact_request("wechat", "req1", actionable=False)
    app, _ = make_app(tmp_path, fake.url)
    async with app.router.lifespan_context(app):
        async with client(app, "core-assistant") as http:
            response = await http.post("/wechat/v1/contact-requests/req1/accept", json={"expectedVersion": "1"})
            assert response.status_code == 400
            assert response.json()["code"] == "invalid_request"
        async with client(app, "core-owner") as http:
            response = await http.post("/wechat_owner/v1/contact-requests/req1/accept", json={"expectedVersion": "1"})
            assert response.status_code == 403
            assert (await http.get("/wechat_owner/v1/contact-requests")).status_code == 403


@pytest.mark.asyncio
async def test_send_transport_refuses_owner_account_accept(fake):
    sender = HypoWechatSender(fake.url, SEND_TOKEN)
    try:
        with pytest.raises(AgentError):
            await sender.accept_contact_request("wechat-local", "req1", expected_version="1", idempotency_key="k")
        assert sender.transport.blocked == 1
        assert not fake.state.contact_accepts
    finally:
        await sender.aclose()
