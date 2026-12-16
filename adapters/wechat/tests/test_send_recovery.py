import asyncio
import json

import pytest

from adapters.wechat.source import SourceError
from .conftest import client
from .test_assistant_send import make_send_app


def file_part(tmp_path, mime="image/png"):
    files = tmp_path / "files"
    files.mkdir(exist_ok=True)
    (files / "demo").write_bytes(b"test file")
    return {"type": "file", "path": "demo", "mime": mime}


@pytest.mark.parametrize("status,code", [(403, "scope_denied"), (409, "idempotency_conflict"),
                                          (409, "conflict"), (422, "unsupported_quote_type")])
async def test_lost_quote_then_rejection_never_changes_key(tmp_path, fake, monkeypatch, status, code):
    app, _ = make_send_app(tmp_path, fake.url)
    adapter = app.state.adapter
    adapter.bindings["wechat"][0].allow_send_files = True
    sender = adapter.senders["wechat"]
    submit = sender.create_send_task
    attempts = []

    async def lose_response(*args, **kwargs):
        attempts.append((args, kwargs))
        if len(attempts) == 1:
            await submit(*args, **kwargs)
            raise SourceError("unreachable", "断线")
        if len(attempts) == 2:
            raise SourceError(code, "拒绝请求", status)
        return await submit(*args, **kwargs)

    monkeypatch.setattr(sender, "create_send_task", lose_response)
    fake.state.send_sequences["wechat:photo:file:0"] = [
        {"state": "accepted", "adapterReceipt": {"messageId": "img", "serverMessageId": "42"}}]
    fake.state.send_sequences["filehelper"] = ["accepted"]
    body = {"snd_id": "photo", "place_id": "filehelper",
            "content": [file_part(tmp_path), {"type": "text", "text": "图注"}]}
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        for _ in range(2):
            assert (await api.post("/wechat/v1/send", json=body)).status_code == 503
        assert (await api.post("/wechat/v1/send", json=body)).status_code == 200
    assert attempts == [attempts[0]] * 3
    assert attempts[0][1]["idempotency_key"].endswith(":quote")
    assert len(fake.state.send_tasks) == 2


@pytest.mark.parametrize("kind", ["text", "file", "image"])
async def test_lost_single_response_recovers_from_status_after_restart(tmp_path, fake, monkeypatch, kind):
    app, _ = make_send_app(tmp_path, fake.url)
    adapter = app.state.adapter
    adapter.bindings["wechat"][0].allow_send_files = True
    sender = adapter.senders["wechat"]
    method = "create_send_task" if kind == "text" else "create_file_send_task"
    submit = getattr(sender, method)

    async def lose_response(*args, **kwargs):
        await submit(*args, **kwargs)
        raise SourceError("unreachable", "断线")

    monkeypatch.setattr(sender, method, lose_response)
    part = ({"type": "text", "text": "原文"} if kind == "text"
            else file_part(tmp_path, "text/plain" if kind == "file" else "image/png"))
    body = {"snd_id": "one", "place_id": "filehelper", "content": [part]}
    changed = {**body, "content": [{"type": "text", "text": "换了正文"}]}
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        assert (await api.post("/wechat/v1/send", json=body)).status_code == 503
        assert (await api.post("/wechat/v1/send", json=changed)).json()["code"] == "duplicate"
    app, _ = make_send_app(tmp_path, fake.url)
    adapter = app.state.adapter
    adapter.bindings["wechat"][0].allow_send_files = True
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        assert (await api.get("/wechat/v1/send/one")).status_code == 503
        await asyncio.wait_for(adapter.send_continuations["wechat", "one"], 2)
        assert (await api.get("/wechat/v1/send/one")).json()["state"] == "sent"
        assert (await api.post("/wechat/v1/send", json=changed)).json()["code"] == "duplicate"
    assert fake.state.send_calls == [fake.state.send_calls[0]] * 2
    assert len(fake.state.send_tasks) == 1


async def test_mixed_content_and_explicit_sticker_keep_positions(tmp_path, fake):
    app, _ = make_send_app(tmp_path, fake.url)
    app.state.adapter.bindings["wechat"][0].allow_send_files = True
    body = {"snd_id": "mix", "place_id": "filehelper", "content": [
        {"type": "text", "text": "前"}, file_part(tmp_path), {"type": "text", "text": "中"},
        {"type": "sticker", "source": {"kind": "saved", "stickerId": "s"}},
        {"type": "text", "text": "后"}]}
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        assert (await api.post("/wechat/v1/send", json=body)).status_code == 200
    assert [call.get("text", call["kind"]) for call in fake.state.send_calls] == ["前", "image", "中", "sticker", "后"]


@pytest.mark.parametrize("code,status,expected,word", [
    ("unauthorized", 401, "unauthorized", "令牌"), ("auth_required", 401, "unauthorized", "扫码"),
    ("scope_denied", 403, "forbidden", "权限"), ("target_not_allowed", 403, "forbidden", "目标"),
    ("attachment_too_large", 422, "invalid_request", "上限")])
async def test_upstream_rejection_identifies_cause(tmp_path, fake, monkeypatch, code, status, expected, word):
    app, _ = make_send_app(tmp_path, fake.url)

    async def reject(*args, **kwargs):
        raise SourceError(code, "拒绝", status)

    monkeypatch.setattr(app.state.adapter.senders["wechat"], "create_send_task", reject)
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        response = await api.post("/wechat/v1/send", json={"snd_id": "error", "place_id": "filehelper",
            "content": [{"type": "text", "text": "内容"}]})
    assert response.json()["code"] == expected and word in response.json()["message"]


@pytest.mark.parametrize("code,status", [("conflict", 409), ("idempotency_conflict", 409),
                                          ("scope_denied", 403), ("invalid_quote_request", 422)])
async def test_quote_rejection_requires_explicit_unsupported_code(tmp_path, fake, monkeypatch, code, status):
    app, _ = make_send_app(tmp_path, fake.url)
    adapter = app.state.adapter
    adapter.bindings["wechat"][0].allow_send_files = True
    fake.state.send_sequences["wechat:photo:file:0"] = [
        {"state": "accepted", "adapterReceipt": {"messageId": "img", "serverMessageId": "42"}}]
    keys = []

    async def reject(*args, **kwargs):
        keys.append(kwargs["idempotency_key"])
        raise SourceError(code, "拒绝", status)

    monkeypatch.setattr(adapter.senders["wechat"], "create_send_task", reject)
    body = {"snd_id": "photo", "place_id": "filehelper",
            "content": [file_part(tmp_path), {"type": "text", "text": "图注"}]}
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        result = await api.post("/wechat/v1/send", json=body)
        assert result.status_code == (503 if status == 409 else 409)
        _, parts = adapter._load_send_plan("wechat", "photo")
        assert parts[-1]["quote"] == {"messageId": "img", "serverId": "42"}
        assert keys == [parts[-1]["idempotency_key"]] == ["wechat:photo:text:quote"]


async def test_manual_review_stops_remaining_parts_and_persists(tmp_path, fake):
    app, _ = make_send_app(tmp_path, fake.url)
    app.state.adapter.bindings["wechat"][0].multi_bubble_delay_s = 0
    fake.state.send_sequences["wechat:partial:part:1"] = ["needs_review"]
    body = {"snd_id": "partial", "place_id": "filehelper",
            "content": [{"type": "text", "text": text} for text in ("已受理", "待核对", "不应发送")]}
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        response = await api.post("/wechat/v1/send", json=body)
        assert "前 1 段已受理" in response.json()["message"]
        assert not app.state.adapter.send_continuations
    restarted, _ = make_send_app(tmp_path, fake.url)
    async with restarted.router.lifespan_context(restarted), client(restarted, "core-assistant") as api:
        status = await api.get("/wechat/v1/send/partial")
        assert status.json() == response.json() and status.status_code == 409 and not status.json()["retryable"]
        assert "x-hypo-send-outcome" not in status.headers
    assert len(fake.state.send_calls) == 2


async def test_account_snapshot_constrains_capabilities_and_bot_download(tmp_path, fake):
    from .fake_hypo_wechat import agent_message

    fake.state.states["wechat"].update(adapter="wechat-bot-official", capabilities=[
        {"direction": "send", "context": "direct", "kind": kind, "status": "native"}
        for kind in ("text", "image", "file")])
    app, core = make_send_app(tmp_path, fake.url)
    adapter = app.state.adapter
    adapter.bindings["wechat"][0].allow_send_files = True
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        await adapter.step()
        caps = (await api.get("/wechat/v1/capabilities")).json()
        assert caps["can_send"] and caps["can_send_file"] and not caps["can_send_sticker"]
        unsupported = await api.post("/wechat/v1/send", json={"snd_id": "group", "place_id": "10000000003@chatroom",
            "content": [{"type": "text", "text": "群聊"}]})
        assert unsupported.status_code == 400 and not fake.state.send_calls
        message = dict(agent_message(31, "peer", "peer", "附言"), kind="file")
        fake.state.add_event("wechat", message)
        fake.state.attachments["wechat", message["id"]] = [
            {"id": "ilink:asset", "kind": "file", "name": "报告.txt", "status": "pending"}]
        fake.state.attachment_content["wechat", "ilink:asset"] = b"hello"
        await adapter.step()
        assert len([p for _, p, _ in fake.state.requests if p.endswith("/attachments")]) == 1
        text, file = core.events[0]["content"]
        assert "附言" in text["text"] and "报告.txt" in text["text"] and file["type"] == "file"
        fake.state.states["wechat"]["sendState"] = "disabled"
        await adapter.step()
        assert adapter.capabilities("wechat").read_only


async def test_pre_plan_task_review_is_terminal_without_resubmission(tmp_path, fake):
    app, _ = make_send_app(tmp_path, fake.url)
    adapter = app.state.adapter
    fake.state.send_sequences["wechat:old"] = ["queued", "needs_review"]
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        task = await adapter.senders["wechat"].create_send_task("wechat", "filehelper", "历史正文", "wechat:old")
        adapter._save_send_row("wechat", "old", "filehelper", task["id"], task["state"])
        result = await api.get("/wechat/v1/send/old")
        assert result.status_code == 409 and "需人工核对" in result.json()["message"]
        requests = len(fake.state.requests)
        assert (await api.get("/wechat/v1/send/old")).json() == result.json()
        assert len(fake.state.requests) == requests and len(fake.state.send_calls) == 1


async def test_quote_fallback_after_confirmed_unsupported_task(tmp_path, fake):
    app, _ = make_send_app(tmp_path, fake.url)
    app.state.adapter.bindings["wechat"][0].allow_send_files = True
    fake.state.send_sequences["wechat:photo:file:0"] = [
        {"state": "accepted", "adapterReceipt": {"messageId": "img", "serverMessageId": "42"}}]
    fake.state.send_sequences["wechat:photo:text:quote"] = ["queued", "failed:unsupported_quote_type"]
    body = {"snd_id": "photo", "place_id": "filehelper",
            "content": [file_part(tmp_path), {"type": "text", "text": "图注"}]}
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        assert (await api.post("/wechat/v1/send", json=body)).status_code == 200
    assert [call["idempotency_key"] for call in fake.state.send_calls] == [
        "wechat:photo:file:0", "wechat:photo:text:quote", "wechat:photo:text:noquote"]


@pytest.mark.parametrize("options,kind,quality", [
    ({}, "image", None),
    ({"image_quality": "original"}, "image", "original"),
    ({"image_quality": "standard"}, "image", "standard"),
    ({"as_file": True, "image_quality": "standard"}, "file", None),
])
async def test_image_options_and_unrecognized_header(tmp_path, fake, options, kind, quality):
    app, _ = make_send_app(tmp_path, fake.url)
    app.state.adapter.bindings["wechat"][0].allow_send_files = True
    body = {"snd_id": "photo", "place_id": "filehelper", "content": [{**file_part(tmp_path), **options}]}
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        assert (await api.post("/wechat/v1/send", json=body)).status_code == 200
    call, = fake.state.send_calls
    assert call["kind"] == kind
    assert "media" not in call
    assert (call["path"], call["filename"], call["mediaType"]) == (
        str(tmp_path / "files" / "demo"), "demo", "image/png")
    assert (call["imageQuality"] == quality if quality else "imageQuality" not in call)
    query, = [q for method, path, q in fake.state.requests if method == "GET" and path.startswith("/v1/send-tasks/")]
    assert query.startswith("wait_ms=") and 0 < int(query.split("=")[1]) <= 500


async def test_long_image_rejected_before_text_and_can_send_as_file(tmp_path, fake):
    from PIL import Image

    app, _ = make_send_app(tmp_path, fake.url)
    app.state.adapter.bindings["wechat"][0].allow_send_files = True
    part = file_part(tmp_path)
    Image.new("1", (400, 32769)).save(tmp_path / "files" / part["path"], format="PNG")
    body = {"snd_id": "long", "place_id": "filehelper", "content": [{"type": "text", "text": "说明"}, part]}
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        response = await api.post("/wechat/v1/send", json=body)
        assert response.status_code == 400 and not fake.state.send_calls
        error = response.json()
        assert error["code"] == "invalid_request" and not error["retryable"]
        assert all(word in error["message"] for word in ("400×32769", "32768", "切分", "PDF", "as_file=true"))
        part["as_file"] = True
        assert (await api.post("/wechat/v1/send", json=body)).status_code == 200
    assert [call["kind"] for call in fake.state.send_calls] == ["text", "file"]


async def test_partial_failure_keeps_cause_across_replay_and_query(tmp_path, fake):
    app, _ = make_send_app(tmp_path, fake.url)
    app.state.adapter.bindings["wechat"][0].allow_send_files = True
    fake.state.send_sequences["wechat:partial:file:0"] = ["queued", "failed:image_decode_limit"]
    body = {"snd_id": "partial", "place_id": "filehelper",
            "content": [{"type": "text", "text": "说明"}, file_part(tmp_path)]}
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        first = await api.post("/wechat/v1/send", json=body)
        again = await api.post("/wechat/v1/send", json=body)
        status = await api.get("/wechat/v1/send/partial")
    assert first.status_code == again.status_code == status.status_code == 409
    assert first.json() == again.json() == status.json()
    for response in (first, again, status):
        assert json.loads(response.headers["X-Hypo-Partial-Send"]) == {
            "accepted_parts": 1, "failed_kind": "image", "confirmed_not_sent": True, "file_index": 0}
    assert not first.json()["retryable"] and "x-hypo-send-outcome" not in first.headers
    assert all(word in first.json()["message"] for word in (
        "前 1 段已发送", "请勿重发已发文字", "第 2 段（图片）确认未发送", "image_decode_limit"))
    assert len(fake.state.send_calls) == 2


@pytest.mark.parametrize("encoding,size,limit", [
    ("PNG", (8192, 2048), None),
    ("PNG", (8192, 2049), "16,777,216"),
    ("JPEG", (8000, 8000), None),
    ("MPO", (8000, 8000), None),
    ("MPO", (8000, 8001), "64,000,000"),
    ("JPEG", (8000, 8001), "64,000,000"),
    ("PNG", (1350, 11506), None),
    ("JPEG", (32768, 1), None),
    ("JPEG", (32769, 1), "32768"),
])
def test_image_header_limits(monkeypatch, encoding, size, limit):
    from unittest.mock import MagicMock
    from PIL import Image
    from adapters.wechat.service import _check_image_size
    from hypo_agent.schema import AgentError

    image = MagicMock(format=encoding, size=size)
    image.__enter__.return_value = image
    monkeypatch.setattr(Image, "open", lambda path: image)
    if limit:
        with pytest.raises(AgentError, match=limit):
            _check_image_size("test")
    else:
        _check_image_size("test")
    image.load.assert_not_called()


@pytest.mark.parametrize("timeout,expected", [(5, 4000), (2.5, 1500), (1, None), (.5, None)])
async def test_poll_reserves_time_for_http_response(timeout, expected):
    import httpx
    from adapters.wechat.source import HypoWechatSender

    def handle(request):
        wait = request.url.params.get("wait_ms")
        assert (int(wait) if wait else None) == expected
        assert int(wait or 0) < request.extensions["timeout"]["read"] * 1000
        return httpx.Response(200, json={"id": "job", "state": "queued"})

    sender = HypoWechatSender("http://upstream", None, timeout=timeout, transport=httpx.MockTransport(handle))
    try:
        assert (await sender.get_send_task("job", wait_ms=5000))["state"] == "queued"
    finally:
        await sender.aclose()


async def test_poll_long_wait_and_legacy_backoff(tmp_path, fake, monkeypatch):
    from types import SimpleNamespace
    from adapters.wechat import service
    from adapters.wechat.config import ChannelBinding

    app, _ = make_send_app(tmp_path, fake.url)
    adapter = app.state.adapter
    sender = adapter.senders["wechat"]
    binding = ChannelBinding(channel_id="wechat", account="wechat")
    clock = 0.0
    pauses = []
    waits = []

    async def fetch(task_id, *, wait_ms):
        nonlocal clock
        waits.append(wait_ms)
        if len(waits) == 1:
            clock += 5
        return {"state": "accepted" if len(waits) == 5 else "queued"}

    async def sleep(delay):
        nonlocal clock
        pauses.append(delay)
        clock += delay

    monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(service, "asyncio", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(sender, "get_send_task", fetch)
    async with app.router.lifespan_context(app):
        result = await adapter._poll_send_task(binding, sender, "job", {"state": "queued"},
            lambda task: True if task["state"] == "accepted" else None, timeout_s=7)
    assert result and waits[:2] == [5000, 2000]
    assert pauses == [.15, .3, .5] and waits[-1] in (1049, 1050)
