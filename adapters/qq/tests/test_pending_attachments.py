import json
import time

import pytest
from pydantic import ValidationError

from adapters.qq.config import QQConfig
from adapters.qq.source import SourceError
from .fake_hypo_qq import qq_message

GROUP = "group:1004452001"
FRIEND = "u_friend_stable_0003"
DIRECT = f"c2c:{FRIEND}"


def _pending_rows(adapter):
    return adapter.store.db.execute(
        "SELECT channel, message_id, source_id, downloaded_ids, attempts, next_retry_at "
        "FROM qq_pending_attachments ORDER BY message_id"
    ).fetchall()


@pytest.mark.asyncio
@pytest.mark.parametrize("conversation,kind,segment,expected_prefix,asset_name,payload,mime,content_type", [
    (DIRECT, "file", {"kind": "file", "rawType": 3, "name": "周报.txt"},
     "[文件：周报.txt]", "周报.txt", b"weekly report", "text/plain", "file"),
    (GROUP, "voice", {"kind": "voice", "rawType": 4, "duration": 7},
     "[语音 7秒]", "留言.ogg", b"OggSvoice", "audio/ogg", "voice"),
])
async def test_pending_file_and_voice_notify_immediately_then_supplement(
    fake, make_adapter, monkeypatch, conversation, kind, segment, expected_prefix,
    asset_name, payload, mime, content_type,
):
    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    app, core = make_adapter(fake.url, start_from="beginning",
                             attachment_pending_retry_delays_s=(3.0, 8.0))
    adapter = app.state.adapter

    msg = qq_message(1, conversation, FRIEND, None, kind=kind)
    msg["metadata"]["segments"] = [segment]
    mid = msg["id"]
    asset_id = f"{mid}:0"
    asset = {"id": asset_id, "accountId": "qq-local", "messageId": mid,
             "kind": kind, "name": asset_name, "status": "pending", "reason": "waiting"}
    fake.state.attachments["qq-local", mid] = [asset]
    fake.state.add_event("qq-local", msg)

    await adapter.step()

    assert len(core.events) == 1
    first = core.events[0]
    assert first["dedup_key"] == f"qq_owner:{mid}"
    assert first["content"] == [
        {"type": "text", "text": f"{expected_prefix}\n[附件暂未就绪，可按消息编号补查]"}
    ]
    rows = _pending_rows(adapter)
    assert len(rows) == 1
    channel_id, row_mid, source_id, dl_ids, attempts, next_retry = rows[0]
    assert (channel_id, row_mid, source_id, json.loads(dl_ids), attempts) == (
        "qq_owner", mid, mid, [], 0
    )
    assert next_retry == pytest.approx(1003.0)

    # Not yet due: does not re-query attachments or push anything extra.
    req_before = len(fake.state.requests)
    now[0] = 1002.9
    await adapter.step()
    assert len(core.events) == 1
    assert not any(path.endswith("/attachments") for _, path, _ in fake.state.requests[req_before:])

    # File lands on disk and becomes available.
    asset["status"] = "available"
    fake.state.attachment_content["qq-local", asset_id] = (payload, mime)
    now[0] = 1003.0
    await adapter.step()

    assert len(core.events) == 2
    supplement = core.events[1]
    assert supplement["dedup_key"].startswith("qq_owner:attachment-update:")
    assert supplement["reply_to"] == mid
    assert supplement["place"] == first["place"]
    assert supplement["sender"] == first["sender"]
    assert supplement["from_self"] is False
    assert supplement["seen_from"] == "owner"
    assert "passive_system" not in supplement
    assert "mentions_owner" not in supplement
    assert not supplement["mentions_assistant"]
    assert supplement["content"][0] == {"type": "text", "text": "[补收附件]"}
    part = supplement["content"][1]
    assert part["type"] == content_type
    assert part["name"] == asset_name
    assert (adapter.files_root / part["path"]).read_bytes() == payload
    assert _pending_rows(adapter) == []
    assert fake.writes() == []


@pytest.mark.asyncio
async def test_cdn_on_demand_409_enters_pending_and_recovers(fake, make_adapter, monkeypatch):
    now = [2000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    app, core = make_adapter(fake.url, start_from="beginning",
                             attachment_pending_retry_delays_s=(3.0, 8.0))
    adapter = app.state.adapter

    msg = qq_message(2, DIRECT, FRIEND, None, kind="file")
    msg["metadata"]["segments"] = [{"kind": "file", "rawType": 3, "name": "延迟.pdf"}]
    mid = msg["id"]
    asset_id = f"{mid}:0"
    fake.state.attachments["qq-local", mid] = [
        {"id": asset_id, "accountId": "qq-local", "messageId": mid,
         "kind": "file", "name": "延迟.pdf", "status": "pending", "reason": "cdn_on_demand"},
    ]
    # No entry in attachment_content yet -> FakeServer returns 409 attachment_pending.
    fake.state.add_event("qq-local", msg)

    await adapter.step()
    assert len(core.events) == 1
    assert "附件暂未就绪" in core.events[0]["content"][0]["text"]
    assert len(_pending_rows(adapter)) == 1

    fake.state.attachment_content["qq-local", asset_id] = (b"%PDF-late", "application/pdf")
    now[0] = 2003.0
    await adapter.step()
    assert len(core.events) == 2
    assert core.events[1]["reply_to"] == mid
    assert core.events[1]["content"][1]["name"] == "延迟.pdf"
    assert (adapter.files_root / core.events[1]["content"][1]["path"]).read_bytes() == b"%PDF-late"
    assert _pending_rows(adapter) == []


@pytest.mark.asyncio
async def test_mixed_attachments_skip_already_downloaded_asset_and_variants(fake, make_adapter, monkeypatch):
    now = [3000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    app, core = make_adapter(fake.url, start_from="beginning",
                             attachment_pending_retry_delays_s=(3.0, 8.0))
    adapter = app.state.adapter

    msg = qq_message(3, GROUP, FRIEND, None, kind="image")
    msg["metadata"]["segments"] = [
        {"kind": "image", "rawType": 2},
        {"kind": "file", "rawType": 3, "name": "附件.txt"},
    ]
    mid = msg["id"]
    img_id = f"{mid}:0:normal"
    img_hd_id = f"{mid}:0:hd"
    file_id = f"{mid}:1"
    file_asset = {"id": file_id, "accountId": "qq-local", "messageId": mid,
                  "kind": "file", "name": "附件.txt", "status": "pending", "reason": "waiting"}
    fake.state.attachments["qq-local", mid] = [
        {"id": img_id, "accountId": "qq-local", "messageId": mid,
         "kind": "image", "variant": "normal", "status": "available", "name": "图.gif"},
        {"id": img_hd_id, "accountId": "qq-local", "messageId": mid,
         "kind": "image", "variant": "hd", "status": "pending"},
        file_asset,
    ]
    fake.state.attachment_content["qq-local", img_id] = (b"GIF89a-first", "image/gif")
    fake.state.add_event("qq-local", msg)

    await adapter.step()
    assert len(core.events) == 1
    first = core.events[0]
    assert len(first["content"]) == 2
    assert first["content"][1]["type"] == "image"
    assert "附件暂未就绪" in first["content"][0]["text"]
    rows = _pending_rows(adapter)
    assert len(rows) == 1
    assert json.loads(rows[0][3]) == [img_id]

    # Now both the HD image variant and the pending file become available.
    # Retry MUST skip the entire image variant group and only supplement file_id.
    fake.state.attachments["qq-local", mid][1]["status"] = "available"
    fake.state.attachment_content["qq-local", img_hd_id] = (b"GIF89a-hd", "image/gif")
    file_asset["status"] = "available"
    fake.state.attachment_content["qq-local", file_id] = (b"delayed file", "text/plain")
    req_before = len(fake.state.requests)

    now[0] = 3003.0
    await adapter.step()

    retry_paths = [path for _, path, _ in fake.state.requests[req_before:]]
    assert not any(img_id in path or img_hd_id in path for path in retry_paths)
    assert len(core.events) == 2
    supplement = core.events[1]
    assert supplement["reply_to"] == mid
    assert len(supplement["content"]) == 2
    assert supplement["content"][0] == {"type": "text", "text": "[补收附件]"}
    assert supplement["content"][1]["type"] == "file"
    assert supplement["content"][1]["name"] == "附件.txt"
    assert _pending_rows(adapter) == []


@pytest.mark.asyncio
async def test_video_cover_downloaded_first_only_body_supplemented(fake, make_adapter, monkeypatch):
    now = [3500.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    app, core = make_adapter(fake.url, start_from="beginning",
                             attachment_pending_retry_delays_s=(3.0, 8.0))
    adapter = app.state.adapter

    msg = qq_message(35, DIRECT, FRIEND, None, kind="video")
    msg["metadata"]["segments"] = [{"kind": "video", "rawType": 5, "duration": 10}]
    mid = msg["id"]
    body_id = f"{mid}:0:normal"
    thumb_id = f"{mid}:0:thumbnail"
    fake.state.attachments["qq-local", mid] = [
        {"id": body_id, "accountId": "qq-local", "messageId": mid,
         "kind": "video", "variant": "normal", "name": "视频.mp4", "status": "pending", "mimeType": "video/mp4"},
        {"id": thumb_id, "accountId": "qq-local", "messageId": mid,
         "kind": "video", "variant": "thumbnail", "name": "视频.mp4", "status": "available", "mimeType": "image/png"},
    ]
    fake.state.attachment_content["qq-local", thumb_id] = (b"\x89PNG\r\n\x1a\n", "image/png")
    fake.state.add_event("qq-local", msg)

    await adapter.step()
    assert len(core.events) == 1
    assert core.events[0]["content"][1]["type"] == "image"
    assert json.loads(_pending_rows(adapter)[0][3]) == [thumb_id]

    fake.state.attachments["qq-local", mid][0]["status"] = "available"
    fake.state.attachment_content["qq-local", body_id] = (b"mp4-body", "video/mp4")
    now[0] = 3503.0
    await adapter.step()

    assert len(core.events) == 2
    assert len(core.events[1]["content"]) == 2
    assert core.events[1]["content"][1]["name"] == "视频.mp4"
    assert core.events[1]["content"][1]["type"] == "file"
    assert _pending_rows(adapter) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("same_page", [False, True])
async def test_recalled_message_cleans_pending_and_skips_supplement(fake, make_adapter, monkeypatch, same_page):
    now = [4000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    app, core = make_adapter(fake.url, start_from="beginning",
                             attachment_pending_retry_delays_s=(3.0, 8.0))
    adapter = app.state.adapter

    msg = qq_message(4, GROUP, FRIEND, None, kind="file")
    msg["metadata"]["segments"] = [{"kind": "file", "rawType": 3, "name": "撤回.txt"}]
    mid = msg["id"]
    asset_id = f"{mid}:0"
    asset = {"id": asset_id, "accountId": "qq-local", "messageId": mid,
             "kind": "file", "name": "撤回.txt", "status": "pending"}
    fake.state.attachments["qq-local", mid] = [asset]
    recall = {**msg, "recallState": "recalled", "kind": "recall", "direction": "system",
              "text": "对方撤回了一条消息",
              "metadata": {"segments": [{"rawType": 8}], "systemEvent": "recall"}}
    fake.state.add_event("qq-local", msg)
    if same_page:
        fake.state.add_event("qq-local", recall, type_="message.recalled")
        await adapter.step()
    else:
        await adapter.step()
        assert len(_pending_rows(adapter)) == 1
        fake.state.add_event("qq-local", recall, type_="message.recalled")
        await adapter.step()

    assert _pending_rows(adapter) == []
    asset["status"] = "available"
    fake.state.attachment_content["qq-local", asset_id] = (b"secret", "text/plain")
    now[0] = 4010.0
    await adapter.step()
    assert not any(e["dedup_key"].startswith("qq_owner:attachment-update:") for e in core.events)


@pytest.mark.asyncio
async def test_excluded_place_cleans_pending_without_fetching(fake, make_adapter, monkeypatch):
    now = [4500.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    app, core = make_adapter(fake.url, start_from="beginning",
                             attachment_pending_retry_delays_s=(3.0, 8.0))
    adapter = app.state.adapter

    msg = qq_message(45, GROUP, FRIEND, None, kind="file")
    msg["metadata"]["segments"] = [{"kind": "file", "rawType": 3, "name": "排除.txt"}]
    mid = msg["id"]
    fake.state.attachments["qq-local", mid] = [
        {"id": f"{mid}:0", "accountId": "qq-local", "messageId": mid, "kind": "file", "status": "pending"},
    ]
    fake.state.add_event("qq-local", msg)
    await adapter.step()
    assert len(_pending_rows(adapter)) == 1

    adapter.bindings["qq_owner"].exclude_places.append(GROUP)
    now[0] = 4503.0
    await adapter.step()
    assert _pending_rows(adapter) == []
    assert not any(e["dedup_key"].startswith("qq_owner:attachment-update:") for e in core.events)


@pytest.mark.asyncio
async def test_exhausted_default_six_retries_and_terminal_failed_cleanup(fake, make_adapter, monkeypatch):
    now = [5000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    delays = adapter.config.attachment_pending_retry_delays_s
    assert delays == (3.0, 8.0, 15.0, 30.0, 60.0, 120.0)

    m1 = qq_message(5, DIRECT, FRIEND, None, kind="file")
    m1["metadata"]["segments"] = [{"kind": "file", "rawType": 3, "name": "永远不到.txt"}]
    m2 = qq_message(6, DIRECT, FRIEND, None, kind="file")
    m2["metadata"]["segments"] = [{"kind": "file", "rawType": 3, "name": "明确失败.txt"}]
    fake.state.attachments["qq-local", m1["id"]] = [
        {"id": f"{m1['id']}:0", "accountId": "qq-local", "messageId": m1["id"],
         "kind": "file", "name": "永远不到.txt", "status": "pending"},
    ]
    m2_asset = {"id": f"{m2['id']}:0", "accountId": "qq-local", "messageId": m2["id"],
                "kind": "file", "name": "明确失败.txt", "status": "pending"}
    fake.state.attachments["qq-local", m2["id"]] = [m2_asset]
    fake.state.add_event("qq-local", m1)
    fake.state.add_event("qq-local", m2)

    await adapter.step()
    assert len(_pending_rows(adapter)) == 2

    # Turn m2 into explicit failed before retry #1.
    m2_asset["status"] = "failed"
    for idx in range(len(delays)):
        now[0] += delays[idx]
        await adapter.step()
        rows = _pending_rows(adapter)
        if idx < len(delays) - 1:
            assert len(rows) == 1
            assert rows[0][1] == m1["id"]
            assert rows[0][4] == idx + 1
            assert rows[0][5] == pytest.approx(now[0] + delays[idx + 1])
        else:
            assert rows == []

    # After cleanup, further steps do not re-query attachments for m1 or m2.
    req_before = len(fake.state.requests)
    now[0] += 1000.0
    await adapter.step()
    assert not any(path.endswith("/attachments") for _, path, _ in fake.state.requests[req_before:])
    assert not any(e["dedup_key"].startswith("qq_owner:attachment-update:") for e in core.events)


@pytest.mark.asyncio
async def test_transient_upstream_errors_backoff_and_recover(fake, make_adapter, monkeypatch):
    now = [6000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    app, core = make_adapter(fake.url, start_from="beginning",
                             attachment_pending_retry_delays_s=(3.0, 8.0, 15.0))
    adapter = app.state.adapter

    msg = qq_message(7, DIRECT, FRIEND, None, kind="file")
    msg["metadata"]["segments"] = [{"kind": "file", "rawType": 3, "name": "恢复.txt"}]
    mid = msg["id"]
    asset_id = f"{mid}:0"
    asset = {"id": asset_id, "accountId": "qq-local", "messageId": mid,
             "kind": "file", "name": "恢复.txt", "status": "pending"}
    fake.state.attachments["qq-local", mid] = [asset]
    fake.state.add_event("qq-local", msg)
    await adapter.step()
    assert len(_pending_rows(adapter)) == 1

    orig_list = adapter.source.list_attachments
    orig_download = adapter.source.download_attachment

    async def fail_list(account, message_id):
        raise SourceError("unreachable", "network down")

    # Retry #1: list_attachments raises transient SourceError -> backoff without deleting.
    monkeypatch.setattr(adapter.source, "list_attachments", fail_list)
    now[0] = 6003.0
    await adapter.step()
    rows = _pending_rows(adapter)
    assert len(rows) == 1
    assert rows[0][4] == 1
    assert rows[0][5] == pytest.approx(6003.0 + 8.0)

    # Retry #2: list succeeds as available, download raises transient unreachable -> backoff.
    monkeypatch.setattr(adapter.source, "list_attachments", orig_list)
    asset["status"] = "available"

    async def fail_download(*args, **kwargs):
        raise SourceError("unreachable", "stream interrupted")

    monkeypatch.setattr(adapter.source, "download_attachment", fail_download)
    now[0] = 6011.0
    await adapter.step()
    rows = _pending_rows(adapter)
    assert len(rows) == 1
    assert rows[0][4] == 2
    assert rows[0][5] == pytest.approx(6011.0 + 15.0)

    # Retry #3: download succeeds -> supplement emitted & pending cleared.
    monkeypatch.setattr(adapter.source, "download_attachment", orig_download)
    fake.state.attachment_content["qq-local", asset_id] = (b"recovered!", "text/plain")
    now[0] = 6026.0
    await adapter.step()
    assert len(core.events) == 2
    assert core.events[1]["reply_to"] == mid
    assert (adapter.files_root / core.events[1]["content"][1]["path"]).read_bytes() == b"recovered!"
    assert _pending_rows(adapter) == []


def test_config_validates_pending_retry_delays():
    base = {"channels": [{"channel_id": "qq", "account": "qq"}]}
    assert QQConfig.model_validate({**base, "attachment_pending_retry_delays_s": []}).attachment_pending_retry_delays_s == ()
    for bad in ([-1.0], [float("nan")], [float("inf")]):
        with pytest.raises(ValidationError):
            QQConfig.model_validate({**base, "attachment_pending_retry_delays_s": bad})
