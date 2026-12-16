import hashlib
from pathlib import Path
from unittest.mock import ANY, DEFAULT, AsyncMock, call

import httpx
import pytest
from pydantic import ValidationError

from adapters.wechat.attachments import fetch_files
from adapters.wechat.config import WechatConfig
from adapters.wechat.source import HypoWechatSender, HypoWechatSource, SourceError
from .conftest import client
from .fake_hypo_wechat import agent_message, local_message


def attachment(message, **fields):
    return {"id": "asset:" + message["id"], "accountId": message["accountId"], "messageId": message["id"],
            "kind": "file", "status": "available", **fields}


async def test_local_reader_title_and_assistant_media_names_are_kept(fake, make_adapter, tmp_path):
    app, core = make_adapter(fake.url, data_dir=tmp_path / "core" / "wechat", start_from="beginning")
    local = local_message(10, "group@chatroom", "sender", None, kind="file")
    local["metadata"]["app"] = {"title": "实验室大纲.txt"}
    assistant = dict(agent_message(11, "assistant-group@chatroom", "sender", None), kind="file")
    assistant["metadata"]["media"] = [{"filename": "排班.csv"}]
    named_by_asset = local_message(12, "group@chatroom", "sender", None, kind="file")
    for message, name, content in [(local, None, b"local"), (assistant, None, b"assistant"),
                                   (named_by_asset, "../../通知.md", b"upstream")]:
        account = message["accountId"]
        asset = attachment(message, size=len(content), name=name)
        fake.state.attachments[account, message["id"]] = [asset]
        fake.state.attachment_content[account, asset["id"]] = content
        fake.state.add_event(account, message)
    fake.state.add_event("wechat-local", local, type_="message.recalled")
    await app.state.adapter.step()
    received = {event["dedup_key"]: event["content"] for event in core.events}
    for message, name, channel, content in [(local, "实验室大纲.txt", "wechat_owner", b"local"),
            (assistant, "排班.csv", "wechat", b"assistant"), (named_by_asset, "通知.md", "wechat_owner", b"upstream")]:
        label, file = received[f"{channel}:{message['id']}"]
        assert label["text"] == f"[文件：{name}]"
        assert file["type"] == "file" and file["name"] == name and file["size"] == len(content)
        assert file["mime"].startswith("text/plain")
        assert Path(file["path"]).parts[0] == channel
        assert (tmp_path / "core" / "files" / file["path"]).read_bytes() == content
    assert received[f"wechat_owner:{local['id']}:recall"] == [{"type": "text", "text": "[撤回了一条消息]"}]
    attachment_requests = [(method, path) for method, path, _ in fake.state.requests if "attachments" in path]
    assert len(attachment_requests) == 6 and {method for method, _ in attachment_requests} == {"GET"}


@pytest.mark.parametrize("status,problem,label,download", [
    ("pending", "pending", "暂未就绪", True), ("failed", None, "获取失败", False),
    ("unsupported", None, "暂不支持", False), ("available", "size", "超过下载大小上限", False),
    ("available", "header", "超过下载大小上限", True), ("available", "stream", "超过下载大小上限", True),
    ("available", "list", "未授予附件读取权限", False), ("available", "download", "获取失败", True),
    ("available", "disk", "无法保存", True),
])
async def test_unreadable_files_still_forward_the_name_and_status(fake, make_adapter, tmp_path,
                                                                status, problem, label, download):
    app, core = make_adapter(fake.url, data_dir=tmp_path / "core" / "wechat", start_from="beginning",
                             attachment_max_bytes=4, attachment_pending_retry_delays_s=[])
    message = local_message(20, "group@chatroom", "sender", None, kind="file")
    message["metadata"]["app"] = {"title": "文件.txt"}
    asset = attachment(message, status=status, size=5 if problem == "size" else None)
    fake.state.attachments["wechat-local", message["id"]] = 403 if problem == "list" else [asset]
    fake.state.attachment_content["wechat-local", asset["id"]] = {
        "pending": 409, "download": 500, "header": b"oversized", "stream": [b"abc", b"xyz"],
    }.get(problem, b"1234")
    if problem == "disk":
        (tmp_path / "core" / "files").write_text("not a directory")
    fake.state.add_event("wechat-local", message)
    await app.state.adapter.step()
    event, = core.events
    part, = event["content"]
    assert part["type"] == "text" and part["text"].startswith("[文件：文件.txt（")
    assert label in part["text"] and app.state.adapter.cursor() == "1"
    assert any(path.endswith("/content") for _, path, _ in fake.state.requests) is download
    if problem in ("size", "header", "stream"):
        expected = {"size": "文件大小 5", "header": "文件大小 9", "stream": "已接收至少 6"}
        assert expected[problem] + " 字节，上限 4 字节" in part["text"]


@pytest.fixture
async def source():
    # Exercise the real streaming and storage code while controlling listing and retry order.
    source = AsyncMock(spec=HypoWechatSource)
    source.bodies = {}

    def respond(request):
        asset_id = request.url.path.split("/")[-2]
        return httpx.Response(200, content=source.bodies.get(asset_id, asset_id.encode()))

    client = HypoWechatSource("https://wechat.test", None, transport=httpx.MockTransport(respond))
    source.save_attachment = AsyncMock(wraps=client.save_attachment)
    try:
        yield source
    finally:
        await client.aclose()


@pytest.mark.parametrize("outcome", ["exact", "oversized", "disconnected", "header"])
async def test_streaming_attachment_limits_and_cleanup(tmp_path, outcome):
    chunk = b"x" * (64 * 1024)
    limit = len(chunk) * 2
    message = local_message(22, "room@chatroom", "sender", None, kind="file")
    asset = attachment(message, name="file.bin")

    async def body():
        assert outcome != "header", "oversized Content-Length must stop before reading"
        yield chunk
        staged, = tmp_path.iterdir()
        assert staged.stat().st_size == len(chunk)
        if outcome == "disconnected":
            raise httpx.ReadError("connection lost")
        yield chunk
        if outcome == "oversized":
            yield chunk
            pytest.fail("continued reading after crossing the limit")

    def respond(request):
        if request.url.path.endswith("/attachments"):
            return httpx.Response(200, json={"items": [asset]})
        assert request.headers["accept-encoding"] == "identity"
        headers = {"content-length": str(limit + 1)} if outcome == "header" else {}
        return httpx.Response(200, headers=headers, content=body())

    source = HypoWechatSource("https://wechat.test", None, transport=httpx.MockTransport(respond))
    try:
        batch = await fetch_files(source, tmp_path, "wechat", asset["accountId"], message["id"], limit)
    finally:
        await source.aclose()
    item, = batch.items
    if outcome == "exact":
        assert item.status == "available" and item.content.size == limit
        digest = hashlib.sha256(asset["id"].encode() + b"\0" + chunk * 2).hexdigest()
        assert item.content.path == f"wechat/{digest}.bin"
        assert (tmp_path / item.content.path).read_bytes() == chunk * 2
    else:
        assert not list(tmp_path.iterdir())
        if outcome == "disconnected":
            assert item.status == "failed"
        else:
            assert item.status == "oversized"
            amount = f"文件大小 {limit + 1}" if outcome == "header" else f"已接收至少 {limit + len(chunk)}"
            assert f"{amount} 字节，上限 {limit} 字节" in item.message


async def test_in_memory_media_keeps_body_type_and_metadata():
    def respond(request):
        return httpx.Response(200, content=b"data", headers={
            "content-type": "image/png", "x-wechat-image-quality": "hd", "x-qr-code-url": "qr",
        })

    reader = HypoWechatSource("https://wechat.test", None, transport=httpx.MockTransport(respond))
    sender = HypoWechatSender("https://wechat.test", None, transport=httpx.MockTransport(respond))
    try:
        body, mime = await reader.download_attachment("wechat", "asset", 4)
        assert isinstance(body, bytearray) and body == b"data" and mime == "image/png"
        assert await reader.moment_media("wechat", "moment", 0, "hd", 4) == (body, mime, "hd")
        assert await sender.social_image("wechat", "avatars/contact", 4) == (body, mime, "qr")
        assert await sender.media_content("wechat", "sticker", 4) == (body, mime, "hd")
    finally:
        await reader.aclose()
        await sender.aclose()


def test_attachment_limit_configuration():
    assert WechatConfig(channels=[]).attachment_max_bytes == 104_857_600
    assert WechatConfig(channels=[], attachment_max_bytes=209_715_200).attachment_max_bytes == 209_715_200
    with pytest.raises(ValidationError):
        WechatConfig(channels=[], attachment_max_bytes=209_715_201)


@pytest.mark.parametrize("size,status", [
    (28_381_871, "available"), (104_857_600, "available"), (104_857_601, "oversized"),
])
async def test_default_attachment_limit(source, tmp_path, size, status):
    message = local_message(21, "group@chatroom", "sender", None, kind="file")
    asset = attachment(message, name="资料.pdf", size=size)
    source.list_attachments.return_value = [asset]
    limit = WechatConfig(channels=[]).attachment_max_bytes
    batch = await fetch_files(source, tmp_path, "wechat", asset["accountId"], message["id"], limit)
    item, = batch.items
    assert item.status == status
    if status == "available":
        source.save_attachment.assert_awaited_once_with(asset["accountId"], asset["id"], limit, tmp_path, "wechat", ANY)
    else:
        source.save_attachment.assert_not_awaited()


async def test_refetch_route_requires_channel_bearer_and_matching_account(fake, make_adapter):
    app, _ = make_adapter(fake.url)
    route = "/wechat_owner/v1/wechat/attachments"
    async with client(app, "wrong") as external:
        assert (await external.get(route, params={"message_id": "1"})).status_code == 401
    async with client(app, "core-owner") as core:
        denied = await core.get(route, params={"message_id": "1", "account": "wechat"})
        assert denied.status_code == 404
    assert not fake.state.requests


@pytest.mark.parametrize("kind,mime,variant,type_,label", [
    ("image", "image/png", "normal", "image", "[图片]"),
    ("sticker", "image/gif", "normal", "image", "[表情]"),
    ("voice", "audio/ogg", "normal", "voice", "[语音]"),
    ("video", "video/mp4", "normal", "file", "[视频]"),
    ("video", "image/png", "thumbnail", "image", "[视频]"),
])
async def test_available_media_keeps_label_and_saves_body(fake, make_adapter, tmp_path, kind, mime, variant, type_, label):
    app, core = make_adapter(fake.url, data_dir=tmp_path / "core" / "wechat", start_from="beginning")
    message = local_message(30, "group@chatroom", "sender", None, kind=kind)
    asset = attachment(message, kind=kind, variant=variant, name="媒体", mimeType=mime)
    account = message["accountId"]
    fake.state.attachments[account, message["id"]] = [asset]
    fake.state.attachment_content[account, asset["id"]] = b"fixture media"
    fake.state.add_event(account, message)
    await app.state.adapter.step()
    text, saved = core.events[0]["content"]
    assert text["text"] == label
    assert (saved["type"], saved["mime"]) == (type_, mime)
    if kind == "sticker":
        assert saved["text"] == "[微信表情]"
    assert (tmp_path / "core" / "files" / saved["path"]).read_bytes() == b"fixture media"


async def test_image_variants_select_single_best_available_without_pending_noise(fake, make_adapter, tmp_path):
    app, core = make_adapter(fake.url, data_dir=tmp_path / "core" / "wechat", start_from="beginning",
                             attachment_pending_retry_delays_s=[])
    message = local_message(31, "group@chatroom", "sender", None, kind="image")
    account = message["accountId"]
    thumb = attachment(message, id=f"asset:{message['id']}:thumb", kind="image", variant="thumbnail", mimeType="image/jpeg")
    normal = attachment(message, id=f"asset:{message['id']}:normal", kind="image", variant="normal", mimeType="image/png")
    hd = attachment(message, id=f"asset:{message['id']}:hd", kind="image", variant="hd", status="pending")
    fake.state.attachments[account, message["id"]] = [thumb, normal, hd]
    fake.state.attachment_content[account, thumb["id"]] = b"\xff\xd8\xffthumb"
    fake.state.attachment_content[account, normal["id"]] = b"\x89PNG\r\n\x1a\nnormal"
    fake.state.add_event(account, message)
    await app.state.adapter.step()
    text, saved = core.events[0]["content"]
    assert text["text"] == "[图片]"
    assert (saved["type"], saved["mime"]) == ("image", "image/png")
    assert (tmp_path / "core" / "files" / saved["path"]).read_bytes() == b"\x89PNG\r\n\x1a\nnormal"


@pytest.mark.parametrize("kind,variants,expected", [
    ("image", [("thumbnail", "available"), ("original", "available")], "original"),
    ("image", [("thumbnail", "available"), ("standard", "available")], "standard"),
    ("image", [("original", "pending"), ("thumbnail", "available"), ("standard", "available")], "standard"),
    ("image", [("standard", "available"), ("hd", "available"), ("original", "available")], "original"),
    ("image", [("thumbnail", "available"), ("Standard", "available"), ("ORIGINAL", "available")], "ORIGINAL"),
    ("image", [("thumbnail", "available"), ("Standard", "available")], "Standard"),
    ("sticker", [("thumbnail", "failed"), ("original", "available")], "original"),
    ("sticker", [("thumbnail", "pending"), ("original", "available")], "original"),
])
async def test_preferred_variants_on_ingest_and_refetch(fake, make_adapter, tmp_path, kind, variants, expected):
    app, core = make_adapter(fake.url, data_dir=tmp_path / "core" / "wechat", start_from="beginning",
                             attachment_pending_retry_delays_s=[])
    message = local_message(32, "group@chatroom", "sender", None, kind=kind)
    account = message["accountId"]
    assets = [attachment(message, id=f"asset:{message['id']}:{variant}", kind=kind,
                         variant=variant, status=status, mimeType="image/png")
              for variant, status in variants]
    fake.state.attachments[account, message["id"]] = assets
    for asset in assets:
        fake.state.attachment_content[account, asset["id"]] = asset["variant"].encode()
    fake.state.add_event(account, message)
    await app.state.adapter.step()
    _, saved = core.events[0]["content"]
    assert (tmp_path / "core" / "files" / saved["path"]).read_bytes() == expected.encode()

    async with client(app, "core-owner") as external:
        response = await external.get("/wechat_owner/v1/wechat/attachments", params={"message_id": message["id"]})
    assert response.status_code == 200
    item, = response.json()["items"]
    assert item["status"] == "available"
    assert (tmp_path / "core" / "files" / item["content"]["path"]).read_bytes() == expected.encode()


async def test_unavailable_variants_keep_best_primary_status(fake, make_adapter, tmp_path):
    app, _ = make_adapter(fake.url, data_dir=tmp_path / "core" / "wechat", attachment_pending_retry_delays_s=[])
    message = local_message(33, "group@chatroom", "sender", None, kind="image")
    fake.state.attachments[message["accountId"], message["id"]] = [
        attachment(message, kind="image", variant="thumbnail", status="failed"),
        attachment(message, kind="image", variant="normal", status="failed"),
        attachment(message, kind="image", variant="ORIGINAL", status="pending"),
    ]
    asset, = [item for item in fake.state.attachments[message["accountId"], message["id"]]
              if item["status"] == "pending"]
    fake.state.attachment_content[message["accountId"], asset["id"]] = 409
    async with client(app, "core-owner") as external:
        response = await external.get("/wechat_owner/v1/wechat/attachments", params={"message_id": message["id"]})
    assert response.status_code == 200
    item, = response.json()["items"]
    assert item["status"] == "pending"


@pytest.fixture
def image_assets():
    message = agent_message(34, "assistant-group@chatroom", "sender", None)
    return {variant: attachment(message, id=variant, kind="image", variant=variant, mimeType="image/png")
            for variant in ("original", "standard", "thumbnail")}


@pytest.mark.parametrize("initial_available,original_finishes,expected,attempts", [
    (None, True, "original", 2),
    ("thumbnail", True, "original", 2),
    ("thumbnail", False, "thumbnail", 3),
    ("standard", True, "original", 2),
    ("standard", False, "standard", 3),
])
async def test_pending_primary_waits_before_selecting_fallback(source, tmp_path, image_assets, initial_available,
                                                               original_finishes, expected, attempts):
    original = image_assets["original"]
    account, message_id = original["accountId"], original["messageId"]
    initial = [asset | {"status": "available" if variant == initial_available else "pending"}
               for variant, asset in reversed(image_assets.items())]
    latest = initial[:-1] + [original] if original_finishes else initial
    source.list_attachments.side_effect = [initial] + [latest] * (attempts - 1)

    batch = await fetch_files(source, tmp_path, "wechat", account, message_id, 1024, retry_delays=(0, 0))

    item, = batch.items
    assert item.status == "available"
    assert (tmp_path / item.content.path).read_bytes() == expected.encode()
    assert source.mock_calls == [call.list_attachments(account, message_id)] * attempts + [
        call.save_attachment(account, expected, 1024, tmp_path, "wechat", ANY)]


@pytest.mark.parametrize("first_listing", [
    [], OSError("connection reset"), SourceError("unreachable", "offline"),
    SourceError("http_error", "pending", 409), SourceError("http_error", "bad gateway", 502),
], ids=["empty", "oserror", "unreachable", "pending", "bad_gateway"])
async def test_attachment_listing_recovers_after_retry(source, tmp_path, image_assets, first_listing):
    original = image_assets["original"]
    account, message_id = original["accountId"], original["messageId"]
    source.list_attachments.side_effect = [first_listing, [original]]

    batch = await fetch_files(source, tmp_path, "wechat", account, message_id, 1024, retry_delays=(0,))

    item, = batch.items
    assert item.status == "available" and (tmp_path / item.content.path).read_bytes() == b"original"
    assert source.mock_calls == [call.list_attachments(account, message_id),
                                 call.list_attachments(account, message_id),
                                 call.save_attachment(account, "original", 1024, tmp_path, "wechat", ANY)]


@pytest.mark.parametrize("failure", [
    OSError("connection reset"), SourceError("unreachable", "offline"),
    SourceError("http_error", "pending", 409), SourceError("http_error", "bad gateway", 502),
], ids=["oserror", "unreachable", "pending", "bad_gateway"])
@pytest.mark.parametrize("recovers", [True, False])
async def test_transient_primary_download_waits_before_using_thumbnail(source, tmp_path, image_assets, failure, recovers):
    original = image_assets["original"]
    account, message_id = original["accountId"], original["messageId"]
    source.list_attachments.return_value = [image_assets["thumbnail"], original]
    source.save_attachment.side_effect = [failure, DEFAULT] if recovers else [
        failure, failure, DEFAULT]

    batch = await fetch_files(source, tmp_path, "wechat", account, message_id, 1024, retry_delays=(0,))

    item, = batch.items
    expected = "original" if recovers else "thumbnail"
    assert item.status == "available" and (tmp_path / item.content.path).read_bytes() == expected.encode()
    calls = [call.list_attachments(account, message_id),
             call.save_attachment(account, "original", 1024, tmp_path, "wechat", ANY)] * 2
    if not recovers:
        calls.append(call.save_attachment(account, "thumbnail", 1024, tmp_path, "wechat", ANY))
    assert source.mock_calls == calls


@pytest.mark.parametrize("operation,failure,expected", [
    ("list", SourceError("forbidden", "denied", 403), "forbidden"),
    ("list", SourceError("unreachable", "denied", 401), "forbidden"),
    ("list", SourceError("not_found", "missing", 404), "not_found"),
    ("list", SourceError("invalid_response", "bad JSON"), "failed"),
    ("list", SourceError("invalid_id", "bad ID"), "failed"),
    ("download", SourceError("oversized", "too big"), "oversized"),
    ("download", SourceError("http_error", "denied", 403), "forbidden"),
    ("download", SourceError("http_error", "missing", 404), "not_found"),
    ("status", "failed", "failed"),
    ("status", "unavailable", "unavailable"),
], ids=["list-403", "list-401", "list-404", "invalid_response", "invalid_id", "oversized",
        "download-403", "download-404", "failed", "unavailable"])
async def test_permanent_attachment_error_does_not_retry(source, tmp_path, image_assets, operation, failure, expected):
    original = image_assets["original"]
    account, message_id = original["accountId"], original["messageId"]
    source.list_attachments.return_value = [original]
    if operation == "list":
        source.list_attachments.side_effect = failure
    elif operation == "download":
        source.save_attachment.side_effect = failure
    else:
        source.list_attachments.return_value = [original | {"status": failure, "retryable": False}]

    batch = await fetch_files(source, tmp_path, "wechat", account, message_id, 1024, retry_delays=(0, 0))

    item, = batch.items
    assert item.status == expected and item.content is None
    source.list_attachments.assert_awaited_once_with(account, message_id)
    assert source.save_attachment.await_count == (operation == "download")


async def test_retry_reuses_completed_video_body_when_thumbnail_is_pending(source, tmp_path, image_assets):
    original = image_assets["original"] | {"kind": "video", "mimeType": "video/mp4"}
    thumbnail = image_assets["thumbnail"] | {"kind": "video"}
    account, message_id = original["accountId"], original["messageId"]
    source.list_attachments.side_effect = [[original, thumbnail | {"status": "pending"}], [thumbnail, original]]
    source.bodies.update(original=b"body", thumbnail=b"cover")

    batch = await fetch_files(source, tmp_path, "wechat", account, message_id, 1024, retry_delays=(0,))

    assert {item.content.type: (tmp_path / item.content.path).read_bytes() for item in batch.items} == {
        "file": b"body", "image": b"cover"}
    assert source.mock_calls == [call.list_attachments(account, message_id),
                                 call.save_attachment(account, "original", 1024, tmp_path, "wechat", ANY),
                                 call.list_attachments(account, message_id),
                                 call.save_attachment(account, "thumbnail", 1024, tmp_path, "wechat", ANY)]


async def test_direct_fetch_defaults_to_one_attempt(source, tmp_path, image_assets):
    original = image_assets["original"]
    account, message_id = original["accountId"], original["messageId"]
    source.list_attachments.return_value = [original | {"status": "pending"}]
    source.save_attachment.side_effect = SourceError("attachment_pending", "pending", 409)

    batch = await fetch_files(source, tmp_path, "wechat", account, message_id, 1024)

    item, = batch.items
    assert item.status == "pending"
    assert source.mock_calls == [call.list_attachments(account, message_id),
                                 call.save_attachment(account, "original", 1024, tmp_path, "wechat", ANY)]


@pytest.mark.parametrize("entry_point", ["ingest", "refetch"])
async def test_adapter_entry_points_use_configured_attachment_retries(fake, make_adapter, tmp_path, monkeypatch,
                                                               entry_point):
    app, core = make_adapter(fake.url, data_dir=tmp_path / "core" / "wechat", start_from="beginning",
                             attachment_pending_retry_delays_s=[0])
    message = dict(agent_message(35, "assistant-group@chatroom", "sender", None), kind="image")
    account, message_id = message["accountId"], message["id"]
    original = attachment(message, id="original", kind="image", variant="original", mimeType="image/png")
    thumbnail = attachment(message, id="thumbnail", kind="image", variant="thumbnail", mimeType="image/png")
    fake.state.attachments[account, message_id] = [thumbnail, original | {"status": "pending"}]
    fake.state.attachment_content[account, "original"] = b"original"
    fake.state.attachment_content[account, "thumbnail"] = b"thumbnail"
    source = app.state.adapter.source
    list_attachments = source.list_attachments

    async def publish_after_first_list(account, message_id):
        snapshot = await list_attachments(account, message_id)
        fake.state.attachments[account, message_id] = [thumbnail, original]
        return snapshot

    monkeypatch.setattr(source, "list_attachments", publish_after_first_list)
    if entry_point == "ingest":
        fake.state.add_event(account, message)
        await app.state.adapter.step()
        text, saved = core.events[0]["content"]
        assert text["text"] == "[图片]"
    else:
        async with client(app, "core-assistant") as external:
            response = await external.get("/wechat/v1/wechat/attachments", params={"message_id": message_id})
        assert response.status_code == 200
        item, = response.json()["items"]
        assert item["status"] == "available"
        saved = item["content"]

    assert (tmp_path / "core" / "files" / saved["path"]).read_bytes() == b"original"
    requests = [path for _, path, _ in fake.state.requests if "attachments" in path]
    assert len(requests) == 3 and requests[0] == requests[1] and requests[2].endswith("/original/content")


def test_attachment_retry_delay_defaults_and_boundaries():
    assert WechatConfig(channels=[]).attachment_pending_retry_delays_s == [0.5, 1.5, 3.0]
    for delays in ([], [0, 0, 0, 0, 5]):
        assert WechatConfig(channels=[], attachment_pending_retry_delays_s=delays).attachment_pending_retry_delays_s == delays


@pytest.mark.parametrize("delays", [[-0.1], [5.1], [2.5, 2.6], [0] * 6, [float("nan")], [float("inf")], ["bad"]])
def test_invalid_attachment_retry_delays_are_rejected(delays):
    with pytest.raises(ValidationError, match="attachment_pending_retry_delays_s"):
        WechatConfig(channels=[], attachment_pending_retry_delays_s=delays)


@pytest.mark.parametrize(("asset_only", "from_self"), [(False, False), (True, True)])
async def test_late_attachment_update_supplements_an_acknowledged_message_once(fake, make_adapter, caplog,
                                                                             asset_only, from_self):
    app, core = make_adapter(fake.url, start_from="beginning", attachment_pending_retry_delays_s=[])
    adapter = app.state.adapter
    direction = "outgoing" if from_self else "incoming"
    message = dict(agent_message(48, "peer", "peer", None, direction=direction), kind="file")
    account, message_id = message["accountId"], message["id"]
    asset = attachment(message, name="late.txt")
    fake.state.attachments[account, message_id] = [dict(asset, status="pending")]
    fake.state.attachment_content[account, asset["id"]] = 409
    fake.state.add_event(account, message)
    await adapter.step()
    original, = core.events
    assert "暂未就绪" in original["content"][0]["text"]
    assert adapter.store.pending("wechat") == []

    pending = dict(asset, id="still-pending", status="pending")
    fake.state.attachments[account, message_id] = [asset, pending]
    fake.state.attachment_content[account, asset["id"]] = b"late attachment"
    fake.state.requests.clear()
    for _ in range(2):
        fake.state.add_event(account, type_="attachment.updated", origin="catchup")
        source_data = {"assetId": asset["id"]} if asset_only else {"messageId": message_id}
        fake.state.events[-1]["payload"] = {"sourceData": source_data, "attachments": [asset, pending]}
    with caplog.at_level("INFO", logger="adapters.wechat"):
        await adapter.step()

    assert len(core.events) == 2 and core.events[0] == original
    supplement = core.events[1]
    assert supplement["dedup_key"] != original["dedup_key"]
    assert not supplement.get("passive_system") and supplement["reply_to"] == message_id
    assert supplement["from_self"] is original["from_self"] is from_self
    label, part = supplement["content"]
    assert label["text"] == "[补收附件]" and part["name"] == "late.txt"
    assert (adapter.files_root / part["path"]).read_bytes() == b"late attachment"
    assert adapter.cursor() == "3" and adapter.store.pending("wechat") == []
    assert all("still-pending" not in path for _, path, _ in fake.state.requests)
    assert "reason=duplicate_supplement" in caplog.text


@pytest.mark.parametrize("reason", ["no_available_assets", "missing_original", "recalled", "place_excluded"])
async def test_late_attachment_update_skips_with_reason_and_without_upstream_fetch(fake, make_adapter, caplog,
                                                                                   reason):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    place, body = "private-peer", "private message body"
    message = agent_message(50, place, place, body)
    account, message_id = message["accountId"], message["id"]
    if reason != "missing_original":
        fake.state.add_event(account, message)
        await adapter.step()
    if reason == "recalled":
        fake.state.add_event(account, message, type_="message.recalled")
        await adapter.step()
    if reason == "place_excluded":
        adapter.bindings["wechat"][0].exclude_places.append(place)

    ready = attachment(message, name="private-name.txt")
    fake.state.attachments[account, message_id] = [ready]
    hints = [dict(ready, status=status) for status in ("pending", "failed", "unsupported")]
    if reason != "no_available_assets":
        hints.append(ready)
    cursor = fake.state.add_event(account, type_="attachment.updated")
    fake.state.events[-1]["payload"] = {"sourceData": {"messageId": message_id}, "attachments": hints}
    fake.state.requests.clear()
    original_count = len(core.events)
    with caplog.at_level("INFO", logger="adapters.wechat"):
        await adapter.step()

    assert adapter.cursor() == cursor and len(core.events) == original_count
    assert not any("attachments" in path for _, path, _ in fake.state.requests)
    assert f"reason={reason}" in caplog.text
    assert all(value not in caplog.text for value in (place, body, message_id, "private-name.txt"))


async def test_two_pending_independent_images_are_pulled_on_demand(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning", attachment_pending_retry_delays_s=[])
    message = dict(agent_message(49, "peer", "peer", None), kind="image")
    account, message_id = message["accountId"], message["id"]
    first = attachment(message, id="media:1:normal", kind="image", variant="normal", status="pending")
    second = attachment(message, id="media:2:normal", kind="image", variant="normal", status="pending")
    thumb = attachment(message, id="media:1:thumb", kind="image", variant="thumbnail", status="failed")
    fake.state.attachments[account, message_id] = [first, second, thumb]
    first_bytes, second_bytes = b"\x89PNG\r\n\x1a\nfirst", b"\x89PNG\r\n\x1a\nsecond"
    fake.state.attachment_content[account, first["id"]] = first_bytes
    fake.state.attachment_content[account, second["id"]] = second_bytes
    fake.state.add_event(account, message)
    await app.state.adapter.step()
    event, = core.events
    parts = [item for item in event["content"] if item["type"] == "image"]
    assert len(parts) == 2
    assert {(app.state.adapter.files_root / part["path"]).read_bytes() for part in parts} == {first_bytes, second_bytes}


async def test_real_local_reader_ids_select_hd_once_per_fetch(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    account = "wechat-local"
    message = local_message(51, "room@chatroom", "sender", None, kind="image")
    assets = [attachment(message, kind="image", id="local:" + str(i) * 64, variant=variant, mimeType="image/png")
              for i, variant in enumerate(("thumbnail", "normal", "hd"))]
    fake.state.attachments[account, message["id"]] = assets
    for asset in assets:
        fake.state.attachment_content[account, asset["id"]] = asset["variant"].encode()
    fake.state.add_event(account, message)
    adapter = app.state.adapter
    await adapter.step()
    _, image = core.events[0]["content"]
    assert (adapter.files_root / image["path"]).read_bytes() == b"hd"
    item, = (await adapter.fetch_attachments("wechat_owner", message["id"])).items
    assert item.content.path == image["path"]
    downloads = [path for _, path, _ in fake.state.requests if path.endswith("/content")]
    assert len(downloads) == 2 and all(assets[-1]["id"] in path for path in downloads)


@pytest.mark.parametrize("asset_only", [True, False])
async def test_ready_transient_failure_survives_cursor_and_restart(fake, make_adapter, asset_only):
    app, core = make_adapter(fake.url, start_from="beginning", attachment_pending_retry_delays_s=[])
    message = dict(agent_message(52, "peer", "peer", None), kind="file")
    asset = attachment(message, name="补件.txt")
    fake.state.add_event("wechat", message)
    async with app.router.lifespan_context(app):
        await app.state.adapter.step()
        fake.state.attachments["wechat", message["id"]] = [asset]
        fake.state.assets["wechat", asset["id"]] = asset
        fake.state.attachment_content["wechat", asset["id"]] = 503
        fake.state.add_event("wechat", type_="attachment.updated")
        fake.state.events[-1].update(sourceKind="media.ready", payload=(
            {"sourceData": {"assetId": asset["id"]}} if asset_only else {"attachments": [asset]}))
        fake.state.add_event("wechat", agent_message(53, "peer", "peer", "继续收"))
        await app.state.adapter.step()
        assert app.state.adapter.cursor() == "3" and core.events[-1]["content"][0]["text"] == "继续收"
        assert app.state.adapter.store.db.execute("SELECT count(*) FROM wechat_refetch").fetchone()[0] == 1
    fake.state.attachment_content["wechat", asset["id"]] = b"late"
    reopened, _ = make_adapter(fake.url, core=core)
    await reopened.state.adapter.step()
    await reopened.state.adapter.step()
    assert len(core.events) == 3 and core.events[-1]["reply_to"] == message["id"]
    assert not reopened.state.adapter.store.db.execute("SELECT * FROM wechat_refetch").fetchall()


async def test_available_only_still_retries_transient_disconnect(source, tmp_path, image_assets):
    original = image_assets["original"]
    source.list_attachments.return_value = [original, image_assets["thumbnail"] | {"status": "pending"}]
    source.save_attachment.side_effect = [OSError("connection reset"), DEFAULT]
    batch = await fetch_files(source, tmp_path, "wechat", original["accountId"], original["messageId"],
                              1024, retry_delays=(0,), available_only=True)
    item, = batch.items
    assert item.status == "available" and source.save_attachment.await_count == 2


async def test_recall_cancels_failed_ready_retry(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning", attachment_pending_retry_delays_s=[])
    message = dict(agent_message(61, "peer", "peer", None), kind="image")
    adapter = app.state.adapter
    fake.state.add_event("wechat", message)
    await adapter.step()
    asset = attachment(message, kind="image")
    fake.state.attachments["wechat", message["id"]] = [asset]
    fake.state.attachment_content["wechat", asset["id"]] = 503
    fake.state.add_event("wechat", type_="attachment.updated")
    fake.state.events[-1]["payload"] = {"attachments": [asset]}
    await adapter.step()
    fake.state.requests.clear()
    fake.state.add_event("wechat", message, type_="message.recalled")
    await adapter.step()
    assert not any("attachments" in path for _, path, _ in fake.state.requests)
    assert not adapter.store.db.execute("SELECT * FROM wechat_refetch").fetchall()
    assert len(core.events) == 2 and core.events[-1]["passive_system"]
