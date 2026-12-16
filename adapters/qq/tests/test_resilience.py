"""单条坏事件、坏响应和意外异常都不能让收取循环停住。"""
import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from adapters.qq import service
from .fake_hypo_qq import qq_message

FRIEND = "u_friend_stable_0003"
DIRECT = f"c2c:{FRIEND}"


@pytest.mark.parametrize(("start_from", "next_cursor"), [
    ("latest", None), ("latest", "0"), ("beginning", "5"), ("beginning", "4"),
])
async def test_nonadvancing_event_cursor_stops_and_preserves_position(
        fake, make_adapter, monkeypatch, start_from, next_cursor):
    app, _ = make_adapter(fake.url, start_from=start_from)
    adapter = app.state.adapter
    if start_from == "beginning":
        adapter.set_cursor("5")
    requests = []

    async def events(cursor, _):
        requests.append(cursor)
        return {"items": [], "hasMore": True, "nextCursor": next_cursor}

    monkeypatch.setattr(adapter.source, "events", events)
    await asyncio.wait_for(adapter.step(), 2)
    assert requests == ["0" if start_from == "latest" else "5"]
    assert adapter.cursor() == (None if start_from == "latest" else "5")
    assert adapter.last_error == "invalid_cursor"


async def test_directory_pages_stop_at_cursor_cycle(fake, make_adapter, monkeypatch):
    app, _ = make_adapter(fake.url)
    source = app.state.adapter.source
    pages = {None: "a", "a": "b", "b": "a"}
    calls = []

    async def get(path, *, limit, cursor):
        calls.append(cursor)
        return {"items": [cursor], "nextCursor": pages[cursor]}

    monkeypatch.setattr(source, "get", get)
    assert [items async for items in source.pages("/test")] == [[None], ["a"], ["b"]]
    assert calls == [None, "a", "b"]


@pytest.mark.asyncio
async def test_event_without_timestamp_is_skipped_and_cursor_advances(fake, make_adapter, caplog):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    broken = qq_message(1, DIRECT, FRIEND, "机密正文")
    broken.pop("timestamp")
    cursor = fake.state.add_event("qq-local", broken)
    fake.state.events[-1].pop("occurredAt")                 # 兜底时间也没有 -> TypeError
    keyless = qq_message(2, DIRECT, FRIEND, "没有类型")
    fake.state.add_event("qq-local", keyless)
    fake.state.events[-1]["payload"] = {"message": dict(keyless, timestamp="不是时间")}  # ValueError
    fake.state.add_event("qq-local", qq_message(3, DIRECT, FRIEND, "正常"))
    with caplog.at_level("WARNING", logger="adapters.qq"):
        await adapter.step()
    assert [e["content"][0]["text"] for e in core.events] == ["正常"]
    assert adapter.cursor() == "3" and adapter.last_error is None
    skipped = [r.getMessage() for r in caplog.records if "跳过" in r.getMessage()]
    assert any(cursor in m and "TypeError" in m for m in skipped)
    assert all("机密正文" not in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize(("operation", "fail_on", "error"), [
    ("enqueue", 2, sqlite3.OperationalError),
    ("seen", 2, OSError),
    ("set_cursor", 1, sqlite3.OperationalError),
])
async def test_storage_failure_rolls_back_page_and_retries(fake, make_adapter, monkeypatch,
                                                          operation, fail_on, error):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    await adapter.step()
    before = adapter.cursor()
    assert before == "0" and adapter.health("qq_owner").ok is True
    for mid, text in enumerate(("第一条", "第二条"), 1):
        fake.state.add_event("qq-local", qq_message(mid, DIRECT, FRIEND, text))

    target = adapter.store if operation == "enqueue" else adapter
    original = getattr(target, operation)
    calls = 0

    def fail_once(*args):
        nonlocal calls
        calls += 1
        if calls == fail_on:
            raise error("注入存储故障")
        return original(*args)

    monkeypatch.setattr(target, operation, fail_once)
    await adapter.step()
    assert adapter.cursor() == before
    assert adapter.last_error == error.__name__ and adapter.health("qq_owner").ok is False
    assert adapter.store.pending("qq_owner") == [] and core.events == []

    await adapter.step()
    assert adapter.cursor() == "2" and adapter.last_error is None
    assert adapter.health("qq_owner").ok is True
    await adapter.step()
    assert [(e["dedup_key"], e["content"][0]["text"]) for e in core.events] == [
        ("qq_owner:c2c:g1:1", "第一条"), ("qq_owner:c2c:g1:2", "第二条"),
    ]


@pytest.mark.asyncio
async def test_non_json_200_marks_error_then_recovers(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    fake.state.add_event("qq-local", qq_message(1, DIRECT, FRIEND, "在吗"))
    fake.state.broken_events = 1
    await adapter.step()
    assert adapter.last_error == "invalid_response" and core.events == []
    assert adapter.health("qq_owner").ok is False
    await adapter.step()
    assert adapter.last_error is None
    assert [e["content"][0]["text"] for e in core.events] == ["在吗"]


@pytest.mark.asyncio
async def test_run_loop_survives_unexpected_exception(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    calls = []
    original = adapter.refresh_health

    async def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise KeyError("accounts")
        await original()

    adapter.refresh_health = flaky
    fake.state.add_event("qq-local", qq_message(1, DIRECT, FRIEND, "在吗"))
    task = asyncio.create_task(adapter.run())
    try:
        for _ in range(200):
            if core.events:
                break
            await asyncio.sleep(.02)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert len(calls) >= 2 and [e["content"][0]["text"] for e in core.events] == ["在吗"]


@pytest.mark.asyncio
async def test_history_events_only_advance_cursor_by_default(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    fake.state.add_event("qq-local", qq_message(1, DIRECT, FRIEND, "导入的"), origin="initial_import")
    fake.state.add_event("qq-local", qq_message(2, DIRECT, FRIEND, "补读的"), origin="catchup")
    fake.state.add_event("qq-local", qq_message(3, DIRECT, FRIEND, "实时的"))
    await adapter.step()
    assert [e["content"][0]["text"] for e in core.events] == ["实时的"]
    assert adapter.cursor() == "3" and adapter.store.pending("qq_owner") == []


@pytest.mark.asyncio
async def test_forward_history_true_sends_history(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning", forward_history=True)
    fake.state.add_event("qq-local", qq_message(1, DIRECT, FRIEND, "导入的"), origin="initial_import")
    fake.state.add_event("qq-local", qq_message(2, DIRECT, FRIEND, "补读的"), origin="catchup")
    fake.state.add_event("qq-local", qq_message(3, DIRECT, FRIEND, "实时的"))
    await app.state.adapter.step()
    assert [e["content"][0]["text"] for e in core.events] == ["导入的", "补读的", "实时的"]


@pytest.mark.parametrize(("overrides", "window"), [({}, 1800), ({"recent_catchup_s": 300}, 300)])
async def test_recent_catchup_forwards_through_window_boundary(fake, make_adapter, monkeypatch, caplog,
                                                             overrides, window):
    app, core = make_adapter(fake.url, start_from="beginning", **overrides)
    now = datetime(2026, 12, 8, tzinfo=timezone.utc)
    monkeypatch.setattr(service, "time", SimpleNamespace(time=now.timestamp, monotonic=service.time.monotonic))
    cases = ((window - 1, "近期"), (window, "窗口边界"), (window + 1, "隐私正文"),
             (-60, "未来容差边界"), (-61, "未来事件隐私正文"))
    for message_id, (age, body) in enumerate(cases, 1):
        at = now - timedelta(seconds=age)
        stamp = at.replace(tzinfo=None).isoformat() if message_id <= 3 else at.isoformat()
        message = dict(qq_message(message_id, DIRECT, FRIEND, body), timestamp=stamp)
        fake.state.add_event("qq-local", message, origin="catchup")
        fake.state.events[-1]["occurredAt"] = stamp

    adapter = app.state.adapter
    with caplog.at_level("INFO", logger="adapters.qq"):
        await adapter.step()
    assert [e["content"][0]["text"] for e in core.events] == ["近期", "窗口边界", "未来容差边界"]
    assert datetime.fromisoformat(core.events[1]["occurred_at"]) == now - timedelta(seconds=window)
    assert adapter.cursor() == "5"
    assert f"reason=outside_window delay_s={window + 1:.1f} window_s={window}" in caplog.text
    assert f"reason=future_timestamp delay_s=-61.0 window_s={window}" in caplog.text
    assert "隐私正文" not in caplog.text and FRIEND not in caplog.text


@pytest.mark.asyncio
async def test_flush_failure_logs_error_code_only(fake, make_adapter, caplog):
    app, core = make_adapter(fake.url, start_from="beginning", push_batch_size=1)
    adapter = app.state.adapter
    fake.state.add_event("qq-local", qq_message(1, DIRECT, FRIEND, "机密正文"))
    fake.state.add_event("qq-local", qq_message(2, DIRECT, FRIEND, "第二条"))
    core.fail = True
    with caplog.at_level("WARNING", logger="adapters.qq"):
        await adapter.step()
    warnings = [r.getMessage() for r in caplog.records if "送核心失败" in r.getMessage()]
    assert warnings == ["送核心失败（qq_owner），下一轮重送：unavailable"]
    assert all("机密正文" not in r.getMessage() and "core-owner" not in r.getMessage() for r in caplog.records)
    core.fail = False
    await adapter.step()
    assert not core.events
    adapter.pusher.next_allowed_at["qq_owner"] = 0
    await adapter.step()
    assert [e["content"][0]["text"] for e in core.events] == ["机密正文", "第二条"]


@pytest.mark.asyncio
async def test_at_all_and_short_names_do_not_count_as_owner_mention(fake, make_adapter):
    from .fake_hypo_qq import bot_message
    group = "group:1000000021"
    fake.state.conversations["qq-local"] = [{"id": group, "kind": "group", "title": "项目群"}]
    app, core = make_adapter(fake.url, start_from="beginning", channels=[
        {"channel_id": "qq_owner", "account": "qq-local", "owner_names": ["林", " ", "小林"]},
        {"channel_id": "qq", "account": "qq"}])
    s = fake.state
    s.add_event("qq-local", qq_message(1, group, FRIEND, "@所有人 明天开会",
                                       mentions={"all": True, "self": True}))
    s.add_event("qq-local", qq_message(2, group, FRIEND, "贺老师好"))           # 单字称呼忽略
    s.add_event("qq-local", qq_message(3, group, FRIEND, "小林来一下"))
    s.add_event("qq-local", qq_message(4, group, FRIEND, "@我", mentions={"self": True}))
    all_msg = bot_message(5, group, FRIEND, "@所有人 交表", self_=True)
    all_msg["mentions"]["all"] = True
    s.add_event("qq", all_msg)
    await app.state.adapter.step()
    by_id = {e["dedup_key"].rsplit(":", 1)[-1]: e for e in core.events}
    assert not by_id["1"].get("mentions_owner")
    assert not by_id["2"].get("mentions_owner")
    assert by_id["3"]["mentions_owner"] is True
    assert by_id["4"]["mentions_owner"] is True
    assert not by_id["up-5"].get("mentions_assistant") and not by_id["up-5"].get("mentions_owner")


@pytest.mark.asyncio
async def test_directory_failures_fall_back_to_id(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    fake.state.conversations["qq-local"] = [{"id": DIRECT, "title": None, "sourceId": 5, "kind": "direct"}]
    fake.state.contacts["qq-local"] = "不是列表"                     # 坏名录：逐项取字段时 AttributeError，消息也照送
    fake.state.add_event("qq-local", qq_message(1, DIRECT, FRIEND, "第一条"))
    await adapter.step()

    async def broken(*_):
        raise RuntimeError("名录炸了")
    adapter.directory.title_and_kind = broken
    second = qq_message(2, DIRECT, FRIEND, "第二条")
    second["metadata"].pop("senderName")
    fake.state.add_event("qq-local", second)
    await adapter.step()
    assert [e["content"][0]["text"] for e in core.events] == ["第一条", "第二条"]
    assert [e["sender"]["display_name"] for e in core.events] == ["QQ 用户", FRIEND]
    assert all(e["place"]["title"] == DIRECT for e in core.events)
    assert all(e["place"]["kind"] == "direct" for e in core.events)


@pytest.mark.asyncio
async def test_message_placeholders_for_kinds(fake, make_adapter):
    from adapters.qq.mapping import to_raw_event
    from .conftest import OWNER
    binding = type("B", (), {"owner_accounts": [], "owner_names": [], "assistant_accounts": [],
                             "assistant_names": []})()
    channel = type("C", (), {"id": "qq_owner", "seen_from": "owner", "self_account": OWNER})()
    for kind, expected in [("image", "[图片]"), ("voice", "[语音]"), ("video", "[视频]"),
                           ("sticker", "[表情]"), ("file", "[文件]")]:
        message = qq_message(1, DIRECT, FRIEND, None, kind=kind)
        event = to_raw_event(binding, channel, message, place_title=None, sender_name=None,
                             place_kind="direct")
        assert event.content[0].text == expected


@pytest.mark.asyncio
async def test_file_name_from_local_reader_segments(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    file_message = qq_message(1, DIRECT, FRIEND, None, kind="file")
    file_message["metadata"]["segments"] = [
        {"kind": "file", "rawType": 3, "name": "周报.docx", "size": 2048},
    ]
    fake.state.add_event("qq-local", file_message)
    app_file = qq_message(2, DIRECT, FRIEND, None, kind="file")
    app_file["metadata"]["app"] = {"filename": "兼容旧格式.docx"}
    fake.state.add_event("qq-local", app_file)
    await app.state.adapter.step()
    note = "[上游未返回附件记录，可按消息编号补查]"
    assert [e["content"][0]["text"] for e in core.events] == [
        f"[文件：周报.docx]\n{note}", f"[文件：兼容旧格式.docx]\n{note}",
    ]



@pytest.mark.asyncio
async def test_qq_image_variants_dedup_and_metadata_summary(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    msg = qq_message(10, DIRECT, FRIEND, None, kind="image")
    msg["metadata"]["segments"] = [
        {"kind": "image", "rawType": 2, "mediaSubtype": 1, "summary": "[收到]"},
        {"kind": "sticker", "rawType": 6, "faceIndex": 124, "faceText": "[OK]"},
    ]
    mid = msg["id"]
    fake.state.attachments["qq-local", mid] = [
        {"id": f"{mid}:0:thumb", "accountId": "qq-local", "messageId": mid, "kind": "image",
         "variant": "thumbnail", "status": "available", "mimeType": "image/jpeg", "metadata": {"summary": "[收到]"}},
        {"id": f"{mid}:0", "accountId": "qq-local", "messageId": mid, "kind": "image",
         "variant": "normal", "status": "available", "mimeType": "image/gif", "metadata": {"summary": "[收到]"}},
        {"id": f"{mid}:0:hd", "accountId": "qq-local", "messageId": mid, "kind": "image",
         "variant": "hd", "status": "pending", "metadata": {"summary": "[收到]"}},
        {"id": f"{mid}:1", "accountId": "qq-local", "messageId": mid, "kind": "sticker",
         "variant": "normal", "status": "pending", "metadata": {"faceText": "[OK]"}},
    ]
    fake.state.attachment_content["qq-local", f"{mid}:0"] = (b"GIF89a-received", "image/gif")
    fake.state.attachment_content["qq-local", f"{mid}:0:thumb"] = (b"\xff\xd8\xffthumb", "image/jpeg")
    fake.state.add_event("qq-local", msg)
    await app.state.adapter.step()
    event, = core.events
    assert len(event["content"]) == 2
    assert event["content"][0]["text"] == "[动画表情：收到]\n[表情：OK]"
    assert event["content"][1]["type"] == "image"
    assert event["content"][1]["mime"] == "image/gif"
    assert event["content"][1]["name"] == "收到.gif"


@pytest.mark.parametrize("recovered", [True, False])
async def test_invalid_directory_cursor_restarts_once_and_discards_partial_snapshot(
        fake, make_adapter, monkeypatch, caplog, recovered):
    app, _ = make_adapter(fake.url)
    adapter = app.state.adapter
    cursors = []

    async def get(path, *, limit, cursor):
        if path.endswith("contacts"):
            return {"items": []}
        cursors.append(cursor)
        if cursor:
            raise service.SourceError("INVALID_CURSOR", "快照换代")
        if recovered and len(cursors) == 3:
            return {"items": [{"id": FRIEND, "displayName": "新名片"}]}
        return {"items": [{"id": "other", "displayName": "旧名片"}], "nextCursor": "bad"}

    monkeypatch.setattr(adapter.source, "get", get)
    for sender in (FRIEND, "other", FRIEND):
        name = await adapter.directory.name("qq-local", "group:1", sender, "group")
        assert name == ("新名片" if recovered and sender == FRIEND else None)
    assert cursors == ([None, "bad", None] if recovered else [None, "bad", None, "bad"])
    assert caplog.text.count("INVALID_CURSOR") == (0 if recovered else 1)


async def test_health_distinguishes_push_cooldown_collection_and_node(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    fake.state.add_event("qq-local", qq_message(1, DIRECT, FRIEND, "正文"))
    core.fail = True
    await adapter.step()
    core.fail = False
    await adapter.step()
    assert not adapter.health("qq_owner").ok and adapter.health("qq").ok
    detail = await adapter.health_detail("qq_owner")
    assert detail["push_error"] == "unavailable" and detail["pending_events"] == 1
    assert detail["collection_state"] == "live" and detail["node_connection"] == "unavailable"
    adapter.pusher.next_allowed_at["qq_owner"] = 0
    await adapter.step()
    assert adapter.health("qq_owner").ok
    fake.state.states["qq-local"]["tunnel"]["state"] = "disconnected"
    await adapter.step()
    assert not adapter.health("qq_owner").ok
