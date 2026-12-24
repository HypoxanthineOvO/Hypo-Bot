from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from adapters.qq.config import QQChannelBinding
from adapters.qq.source import HypoQQSendClient
from hypo_agent.config.models import Channel
from hypo_agent.schema import AgentError
from .fake_hypo_qq import qq_message


OWNER = {"channel_id": "qq_owner", "account": "qq-local"}
SMALL = {"channel_id": "qq", "account": "qq-small"}
GROUP = "group:123"


@pytest.mark.parametrize("values", [{"send_token_file": "unused"}, {"allow_send": True}])
def test_owner_never_has_send_credentials(values):
    with pytest.raises(ValidationError, match="永久只读"):
        QQChannelBinding(**OWNER, **values)


@pytest.mark.parametrize("values", [{"send_token_file": "unused"}, {"send_allow_all": True}])
def test_assistant_send_requires_token_and_scope(values):
    with pytest.raises(ValidationError):
        QQChannelBinding(**SMALL, allow_send=True, **values)


async def test_write_transport_is_bound_to_account_and_origin(tmp_path):
    path = tmp_path / "fixture"
    binding = QQChannelBinding(**SMALL, allow_send=True, send_allow_all=True, send_token_file=str(path))
    channel = Channel(id="qq", endpoint="http://adapter/qq", token="fixture", seen_from="owner", self_account="1")
    with pytest.raises(ValueError, match="助手渠道"):
        HypoQQSendClient("http://127.0.0.1", channel, binding)
    path.write_text("fixture")
    channel.seen_from = "assistant"

    def unexpected(request):
        pytest.fail("未授权的请求到达传输层")
    client = HypoQQSendClient("http://127.0.0.1", channel, binding, transport=httpx.MockTransport(unexpected))
    async with client.http as http:
        for path in ("/v1/accounts/qq-local/send-tasks", "/v1/accounts/qq-small/resolve-target",
                     "http://localhost/v1/accounts/qq-small/send-tasks", "/v1/webhooks"):
            with pytest.raises(AgentError):
                await http.post(path, headers={"Idempotency-Key": "test"})
        with pytest.raises(AgentError):
            await http.post("/v1/accounts/qq-small/send-tasks")


@pytest.mark.parametrize("legacy", [True, False])
async def test_new_binding_skips_backlog_without_losing_owner_events(fake, make_adapter, legacy):
    app, core = make_adapter(fake.url, channels=[OWNER])
    async with app.router.lifespan_context(app):
        await app.state.adapter.step()
        if legacy:
            app.state.adapter.store.db.execute("DELETE FROM qq_baselines")
    fake.state.add_event("qq-local", qq_message(1, GROUP, "7", "大号待收"))
    fake.state.add_event("qq-small", dict(qq_message(2, GROUP, "7", "旧消息"), accountId="qq-small"))
    owner = dict(OWNER, suppress_places_when_channel_healthy={"qq": [GROUP]})
    app, _ = make_adapter(fake.url, channels=[owner, SMALL], page_limit=1, core=core)
    async with app.router.lifespan_context(app):
        adapter = app.state.adapter
        adapter.online.add("qq")
        assert await adapter.poll_once()
        assert adapter.cursor() == "1"
    fake.state.add_event("qq-small", dict(qq_message(3, GROUP, "7", "新消息"), accountId="qq-small"))
    app, _ = make_adapter(fake.url, channels=[OWNER, SMALL], core=core)
    async with app.router.lifespan_context(app):
        await app.state.adapter.step()
        assert sorted(e["content"][0]["text"] for e in core.events) == ["大号待收", "新消息"]


@pytest.fixture
def shared_app(fake, make_adapter):
    owner = dict(OWNER, suppress_places_when_channel_healthy={"qq": [GROUP]})
    fake.state.states["qq-small"] = {"state": "live"}
    fake.state.accounts["qq-small"] = {"status": "online", "collectionState": "live"}
    return make_adapter(fake.url, channels=[owner, SMALL], start_from="beginning")[0]


def get_count(fake, path):
    return fake.state.requests.count(("GET", path, ""))


async def test_shared_accounts_refresh_deadline(shared_app, fake, monkeypatch):
    adapter = shared_app.state.adapter
    monkeypatch.setattr("adapters.qq.service.time", SimpleNamespace(monotonic=lambda: now))
    async with shared_app.router.lifespan_context(shared_app):
        for now in range(0, 20, 2):
            fake.state.states["qq-small"]["updatedAt"] = now
            fake.state.states["qq-local"]["state"] = "error" if now else "live"
            await adapter.refresh_health()
            assert adapter.online == {"qq"}
        assert get_count(fake, "/v1/health") == 10
        assert get_count(fake, "/v1/accounts") == 1
        due = adapter._accounts_due
        assert 60 <= due <= 120
        fake.state.accounts["qq-small"]["status"] = "offline"
        now = due - 0.01
        await adapter.refresh_health()
        assert adapter.online == {"qq"}
        assert get_count(fake, "/v1/accounts") == 1
        now = due
        await adapter.refresh_health()
        assert not adapter.online
        assert get_count(fake, "/v1/accounts") == 2


async def test_shared_health_changes_refresh_immediately(shared_app, fake):
    adapter = shared_app.state.adapter
    async with shared_app.router.lifespan_context(shared_app):
        for count, (state, tunnel, online) in enumerate([
            ("live", "connected", True), ("error", "connected", False),
            ("live", "connected", True), ("live", "disconnected", False),
            ("live", "connected", True),
        ], 1):
            fake.state.states["qq-small"] = {"state": state, "tunnel": {"state": tunnel}}
            await adapter.refresh_health()
            assert ("qq" in adapter.online) == online
            assert get_count(fake, "/v1/accounts") == count


async def test_shared_accounts_failure_backoff(shared_app, fake, monkeypatch):
    adapter = shared_app.state.adapter
    now = 0
    monkeypatch.setattr("adapters.qq.service.time", SimpleNamespace(monotonic=lambda: now))
    async with shared_app.router.lifespan_context(shared_app):
        await adapter.refresh_health()
        assert adapter.online == {"qq"}
        fake.state.accounts_unavailable = True
        now = adapter._accounts_due
        await adapter.refresh_health()
        assert not adapter.online
        retry = adapter._accounts_due
        assert now + 15 <= retry <= now + 30
        for _ in range(7):
            now += 2
            await adapter.refresh_health()
            assert not adapter.online
        assert get_count(fake, "/v1/accounts") == 2
        now = retry
        await adapter.refresh_health()
        assert get_count(fake, "/v1/accounts") == 3
        fake.state.accounts_unavailable = False
        fake.state.states["qq-small"]["state"] = "catchup"
        await adapter.refresh_health()
        assert get_count(fake, "/v1/accounts") == 4
        assert adapter.online == {"qq"}


async def test_shared_group_fallback(fake, make_adapter):
    owner = dict(OWNER, suppress_places_when_channel_healthy={"qq": [GROUP]})
    app, core = make_adapter(fake.url, channels=[owner, SMALL], start_from="beginning")
    adapter = app.state.adapter
    fake.state.states["qq-small"] = {"state": "live"}
    async with app.router.lifespan_context(app):
        fake.state.accounts["qq-small"] = {"status": "online", "collectionState": "catchup"}
        fake.state.add_event("qq-local", qq_message(1, GROUP, "7", "静默"))
        await adapter.step()
        assert not core.events
        fake.state.states["qq-small"]["state"] = "error"
        fake.state.add_event("qq-local", qq_message(2, GROUP, "7", "接管"))
        for age in (10, 180):
            stamp = datetime.now(timezone.utc) - timedelta(seconds=age)
            message = dict(qq_message(age, GROUP, "7", str(age)), timestamp=stamp.isoformat())
            fake.state.add_event("qq-local", message, origin="catchup")
        await adapter.step()
        assert [e["content"][0]["text"] for e in core.events] == ["接管", "10"]


def test_qq_send_plan_validates_entire_request(tmp_path):
    from adapters.qq.plan import build_plan
    from hypo_agent.schema import AdapterSend

    binding = QQChannelBinding(**SMALL, allow_send=True, send_allowlist=[GROUP], allow_send_files=True,
                               send_token_file="unused")
    root = tmp_path / "files"
    root.mkdir()
    (root / "image.png").write_bytes(b"fixture")
    body = AdapterSend(snd_id="snd_1", place_id=GROUP, reply_to="qq_owner:milky:group:123:1",
                       mentions={"userIds": ["qq:123", "qq_owner:456"]}, content=[
        {"type": "text", "text": " "}, {"type": "text", "text": "第一段"}, {"type": "text", "text": "第二段"},
        {"type": "file", "path": "image.png", "mime": "image/png"},
        {"type": "file", "path": "image.png", "mime": "image/png", "as_file": True},
        {"type": "file", "path": "image.png", "mime": "video/mp4"},
        {"type": "file", "path": "image.png", "mime": "audio/ogg", "as_voice": True},
        {"type": "sticker", "local_path": str(root / "image.png")},
        {"type": "sticker", "source": {"kind": "saved", "stickerId": "cf_star"}},
        {"type": "link", "link": {"title": "标题", "url": "https://example.org"}},
    ])
    parts = build_plan(binding, body, root)
    assert [p["kind"] for p in parts] == ["text", "text", "image", "file", "video", "voice",
                                          "sticker", "sticker", "link"]
    assert parts[0]["quote"] == {"messageId": "milky:group:123:1"}
    assert parts[0]["mentions"] == {"users": ["123", "456"], "all": False}
    assert parts[1] == {"kind": "text", "text": "第二段"}
    assert parts[-2]["savedStickerId"] == "cf_star"
    with pytest.raises(AgentError, match="白名单"):
        build_plan(binding, body.model_copy(update={"place_id": "c2c:42"}), root)
    with pytest.raises(AgentError, match="未开启"):
        build_plan(binding.model_copy(update={"allow_send_files": False}), body, root)
    (root / "escape").symlink_to(tmp_path / "outside")
    body.content[3].path = "escape"
    with pytest.raises(AgentError, match="目录"):
        build_plan(binding, body, root)
