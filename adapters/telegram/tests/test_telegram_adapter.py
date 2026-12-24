import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import sqlite3

import httpx
import pytest
from pydantic import ValidationError
import yaml

from adapters.telegram import create_app
from adapters.telegram.agenda.viewmodel import TZ
from adapters.telegram.client import TelegramBotClient, TelegramError, split_text
from adapters.telegram.config import TelegramChannelBinding, load_env_file
from adapters.telegram.mapping import to_raw_event
from hypo_agent.config.models import Channel
from hypo_agent.schema import AgentError, PlaceTarget, SendContent, SendRequest, TelegramNotifyRequest

CHAT = 8420000001
THREAD = 12345
BOT_TOKEN = "123456789:synthetic_test_token-00000000"
AUTH = {"Authorization": "Bearer fake-channel-token"}
CHANNEL = {"id": "tg", "endpoint": "http://127.0.0.1:18425/tg", "token": "fake-channel-token",
           "seen_from": "assistant", "self_account": "test-bot"}


def api_ok(result):
    return httpx.Response(200, json={"ok": True, "result": result})


def message(update_id=1, **overrides):
    return {"update_id": update_id, "message": {
        "message_id": update_id + 30, "date": 1_730_000_000,
        "chat": {"id": CHAT, "type": "private"}, "from": {"id": 55, "first_name": "小", "last_name": "明"},
        "text": "开始吧", **overrides}}


@pytest.fixture
def telegram_settings(tmp_path):
    env_file = tmp_path / "telegram.env"
    env_file.write_text(f"# Telegram fixture\n\nexport TELEGRAM_BOT_TOKEN = '{BOT_TOKEN}' # local\n"
                        f"TELEGRAM_OWNER_CHAT_ID={CHAT}  # owner\n")
    topics_file = tmp_path / "topics.json"
    topics_file.write_text(json.dumps({"chat_id": CHAT, "topics": {"ops": {"thread_id": THREAD, "name": "运维与邮件日志"}}}))
    binding = {"token_env_file": str(env_file), "allowed_chat_ids": [CHAT, -20],
               "topics_file": str(topics_file), "silent_topics": ["ops"]}
    files = tmp_path / "files"
    files.mkdir()
    config = tmp_path / "telegram.yaml"
    channel = CHANNEL.copy()

    def make(bot, core=None, *, works=None, run_loop=False):
        (tmp_path / "channels.yaml").write_text(yaml.safe_dump({"channels": [channel]}))
        config.write_text(yaml.safe_dump({"channels": [binding], "core_files_dir": str(files)}))
        return create_app(tmp_path, tmp_path / "adapter", "http://core.test", config,
            source_transport=httpx.MockTransport(bot),
            core_http=httpx.AsyncClient(transport=httpx.MockTransport(core or (lambda _: httpx.Response(503)))),
            run_loop=run_loop, works_transport=httpx.MockTransport(works) if works else None)

    return make, binding, channel, files


async def test_env_whitelist_and_owner_read_only_validation(telegram_settings):
    make, binding, channel, _ = telegram_settings
    assert load_env_file(binding["token_env_file"]) == {
        "TELEGRAM_BOT_TOKEN": BOT_TOKEN, "TELEGRAM_OWNER_CHAT_ID": str(CHAT)}
    for ids in ([], ["8420000001"], [True]):
        with pytest.raises(ValidationError):
            TelegramChannelBinding(token_env_file="fixture.env", allowed_chat_ids=ids)
    with pytest.raises(ValidationError):
        TelegramChannelBinding(token_env_file="fixture.env", allowed_chat_ids=[CHAT], token=BOT_TOKEN)
    channel["seen_from"] = "owner"
    app = make(lambda _: pytest.fail("unexpected Telegram request"))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local", headers=AUTH,
    ) as http:
        capabilities = (await http.get("/tg/v1/capabilities")).json()
        assert capabilities["read_only"] and not capabilities["can_send"]
        response = await http.post("/tg/v1/notify", json={"snd_id": "owner-readonly", "text": "ops"})
        assert response.status_code == 403


def test_inbound_mapping_for_topics_media_replies_and_service_updates(telegram_settings):
    _, data, cfg, _ = telegram_settings
    binding, channel = TelegramChannelBinding(**data), Channel(**cfg)
    topics = {THREAD: "运维与邮件日志"}

    def convert(update):
        return to_raw_event(binding, channel, update, topic_names=topics)

    update = message(message_thread_id=THREAD, text=None, caption="附件", document={"file_name": "test\nplan.pdf"},
                     reply_to_message={"message_id": 6, "forum_topic_created": {"name": "运维"}})
    raw = convert(update)
    assert raw.place.id == f"{CHAT}:{THREAD}" and raw.place.title == "Telegram · 运维与邮件日志"
    assert raw.place.kind == "direct" and raw.sender.display_name == "小 明"
    assert raw.content[0].text == "附件\n[文件：test plan.pdf]"
    assert raw.reply_to is None and raw.mentions_assistant and not raw.from_self
    assert raw.dedup_key == f"tg:{CHAT}:31" and raw.occurred_at == datetime.fromtimestamp(1_730_000_000, timezone.utc)
    raw = convert(message(reply_to_message={"message_id": 8}))
    assert raw.reply_to == f"tg:{CHAT}:8" and raw.place.title == "Telegram · 主对话"
    assert convert(message(message_thread_id=13)).place.title == "Telegram · 话题 13"
    for ignored in (message(chat={"id": 42}), message(**{"from": {"id": 55, "is_bot": True}}),
                    message(text=None, pinned_message={"message_id": 1}),
                    {"edited_message": message()["message"]}):
        assert convert(ignored) is None


def test_inbound_mapping_validates_dates_threads_and_group_addressing(telegram_settings):
    _, data, cfg, _ = telegram_settings
    binding, channel = TelegramChannelBinding(**data), Channel(**cfg)

    def convert(**fields):
        return to_raw_event(binding, channel, message(**fields), topic_names={}, bot_username="notify_bot")

    for date in (True, None, "1730000000", 1730000000.0):
        assert convert(date=date) is None
    for thread in (0, -1, True, "12345"):
        assert convert(message_thread_id=thread).place.id == str(CHAT)

    group = {"id": -20, "type": "supergroup"}
    for text in ("闲聊", "@another_bot", "@notify_bot_extra", "someone@notify_bot"):
        assert not convert(chat=group, text=text).mentions_assistant
    assert convert(chat=group, text="你好@Notify_Bot！").mentions_assistant
    assert convert(chat=group, text=None, caption="@notify_bot 请查看", photo=[{}]).mentions_assistant
    assert convert(chat=group, reply_to_message={"message_id": 8, "from": {
        "is_bot": True, "username": "Notify_Bot"}}).mentions_assistant
    assert not convert(chat=group, reply_to_message={"message_id": 8, "from": {"is_bot": True}}).mentions_assistant
    assert not convert(chat=group, reply_to_message={"message_id": 8, "from": {"is_bot": False}}).mentions_assistant


def test_chunking_preserves_text_and_prefers_paragraph_boundaries():
    text = "A" * 3000 + "\n\n" + "🙂" * 4200 + "\n" + "末尾"
    chunks = split_text(text)
    assert chunks[0].endswith("\n\n")
    assert "".join(chunks) == text
    assert all(len(part.encode("utf-16-le")) // 2 <= 4000 for part in chunks)


@pytest.mark.parametrize(("field", "label"), [
    ("audio", "音频"), ("animation", "动图"), ("video_note", "视频留言"), ("location", "位置"),
    ("venue", "场所"), ("contact", "联系人"), ("poll", "投票"),
])
def test_media_placeholders_without_captions(telegram_settings, field, label):
    _, binding, channel, _ = telegram_settings
    raw = to_raw_event(TelegramChannelBinding(**binding), Channel(**channel),
                       message(text=None, **{field: {}}), topic_names={})
    assert raw.content[0].text == f"[{label}]"


def test_caption_quote_retains_reply_id_and_only_own_bot_addresses(telegram_settings):
    _, binding, channel, _ = telegram_settings
    chat = {"id": -20, "type": "supergroup"}
    reply = {"message_id": 7, "caption": "标题\n" + "长" * 200, "from": {"id": 84, "is_bot": True}}
    for sender, addressed in ((84, True), (123, False)):
        raw = to_raw_event(TelegramChannelBinding(**binding), Channel(**channel),
            message(chat=chat, message_thread_id=THREAD, text="知道了", reply_to_message=reply),
            topic_names={}, bot_id=sender)
        assert raw.reply_to == "tg:-20:7"
        assert raw.content[0].text == "[引用前文：标题 " + "长" * 200 + "]\n知道了"
        assert raw.mentions_assistant is addressed


async def test_client_supports_rich_edit_delete_and_callbacks():
    calls = []
    rich = {"blocks": [{"type": "paragraph", "text": "今日安排"}], "skip_entity_detection": True}
    markup = {"inline_keyboard": [[{"text": "刷新", "callback_data": "ag:example"}]]}

    def bot(request):
        method = request.url.path.rsplit("/", 1)[1]
        data = json.loads(request.content)
        calls.append((method, data))
        if method == "getUpdates":
            return api_ok([])
        return api_ok(True if method in ("deleteMessage", "answerCallbackQuery") else {"message_id": 42})

    client = TelegramBotClient(BOT_TOKEN, transport=httpx.MockTransport(bot))
    try:
        await client.get_updates(3, 0)
        await client.send_rich_message(CHAT, rich, message_thread_id=THREAD, reply_markup=markup)
        await client.edit_message_text(CHAT, 42, rich_message=rich, reply_markup={"inline_keyboard": []})
        await client.edit_message_text(CHAT, 42, "<b>今日安排</b>", parse_mode="HTML", reply_markup=markup)
        await client.send_message(CHAT, "今日安排", reply_markup=markup)
        assert await client.delete_message(CHAT, 42) is True
        assert await client.answer_callback_query("q1", "已处理", show_alert=True) is True
    finally:
        await client.aclose()
    assert calls == [
        ("getUpdates", {"offset": 3, "timeout": 0, "allowed_updates": ["message", "callback_query"]}),
        ("sendRichMessage", {"chat_id": CHAT, "message_thread_id": THREAD, "disable_notification": False,
                             "rich_message": rich, "reply_markup": markup}),
        ("editMessageText", {"chat_id": CHAT, "message_id": 42, "rich_message": rich,
                             "reply_markup": {"inline_keyboard": []}}),
        ("editMessageText", {"chat_id": CHAT, "message_id": 42, "text": "<b>今日安排</b>",
                             "parse_mode": "HTML", "reply_markup": markup}),
        ("sendMessage", {"chat_id": CHAT, "disable_notification": False, "text": "今日安排", "reply_markup": markup}),
        ("deleteMessage", {"chat_id": CHAT, "message_id": 42}),
        ("answerCallbackQuery", {"callback_query_id": "q1", "text": "已处理", "show_alert": True}),
    ]


@pytest.mark.parametrize(("status", "description", "flag", "value"), [
    (429, "Too Many Requests", "retry_after", 12),
    (400, "Bad Request: message is not modified", "not_modified", True),
    (400, "Bad Request: message to edit not found", "not_found", True),
    (400, "Bad Request: message can't be deleted", "not_found", True),
])
async def test_client_classifies_retry_and_missing_message(status, description, flag, value):
    response = httpx.Response(status, json={"ok": False, "description": description, "parameters": {"retry_after": 12}})
    client = TelegramBotClient(BOT_TOKEN, transport=httpx.MockTransport(lambda _: response))
    try:
        with pytest.raises(TelegramError) as caught:
            await client.edit_message_text(CHAT, 42, "变更")
        assert getattr(caught.value, flag) == value
        assert not caught.value.ambiguous
    finally:
        await client.aclose()


@pytest.mark.parametrize(("edit_response", "replacement", "message_id", "methods"), [
    (None, None, "71", ["editMessageText"]),
    ("message is not modified", None, "71", ["editMessageText"]),
    ("message to edit not found", None, "72", ["editMessageText", "sendMessage"]),
    ("message to edit not found", "70", "72", ["editMessageText", "sendMessage", "deleteMessage"]),
    ("send directly", "70", "72", ["sendMessage", "deleteMessage"]),
])
async def test_notify_edit_or_replace(telegram_settings, edit_response, replacement, message_id, methods):
    make, _, _, _ = telegram_settings
    calls = []

    def bot(request):
        method = request.url.path.rsplit("/", 1)[1]
        calls.append(method)
        body = json.loads(request.content)
        if method == "editMessageText":
            assert body == {"chat_id": CHAT, "message_id": 71, "text": "<b>更新</b>", "parse_mode": "HTML"}
            if edit_response is None:
                return api_ok({"message_id": 71})
            return httpx.Response(400, json={"ok": False, "description": edit_response})
        if method == "sendMessage":
            assert body["message_thread_id"] == THREAD and body["disable_notification"]
            return api_ok({"message_id": 72})
        assert body == {"chat_id": CHAT, "message_id": 70}
        return httpx.Response(400, json={"ok": False, "description": "message can't be deleted"})

    app = make(bot)
    payload = {"snd_id": "snd_test_edit_replace", "topic": "ops", "text": "<b>更新</b>", "silent": True,
               "edit_message_id": None if edit_response == "send directly" else "71",
               "replace_message_id": replacement}
    async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://adapter.test", headers=AUTH) as http:
        for _ in range(2):
            response = await http.post("/tg/v1/notify", json=payload)
            assert response.json() == {"channel_message_id": message_id}
    assert calls == methods


def test_notify_optional_replacement_fields_preserve_old_wire():
    assert TelegramNotifyRequest(snd_id="a", text="旧请求").model_dump() == {
        "snd_id": "a", "place_id": None, "topic": None, "text": "旧请求", "silent": False, "parse_mode": "HTML",
    }


async def test_bot_html_retry_and_credential_safe_error_logs(caplog):
    calls = []

    async def bot(request):
        data = json.loads(request.content)
        calls.append(data)
        if len(calls) == 1:
            return httpx.Response(400, json={"ok": False, "error_code": 400,
                "description": f"Bad Request: can't parse entities near bot{BOT_TOKEN}"})
        if len(calls) == 2:
            return api_ok({"message_id": 1})
        raise httpx.ReadTimeout(str(request.url), request=request)

    client = TelegramBotClient(BOT_TOKEN, transport=httpx.MockTransport(bot))
    try:
        with caplog.at_level(logging.INFO, logger="httpx"):
            assert await client.send_message(CHAT, "<b>通知 &amp; 提醒</b><broken><![malformed]>", parse_mode="HTML",
                message_thread_id=THREAD, reply_to_message_id=42) == {"message_id": 1}
            with pytest.raises(TelegramError, match="未确认") as exc:
                await client.send_message(CHAT, "text")
        assert BOT_TOKEN not in str(exc.value) and BOT_TOKEN not in caplog.text
        assert "sendMessage" in caplog.text
        assert calls[0]["parse_mode"] == "HTML" and "parse_mode" not in calls[1]
        assert calls[1]["text"] == "通知 & 提醒"
        assert calls[1]["reply_parameters"] == {"message_id": 42, "allow_sending_without_reply": True}
    finally:
        await client.aclose()


async def test_bot_redacts_explicit_and_late_httpcore_loggers(caplog, monkeypatch):
    names = ("httpcore.http11", "httpcore.connection", "httpcore.proxy", "httpcore.socks")
    for name in names:
        monkeypatch.delitem(logging.Logger.manager.loggerDict, name, raising=False)
    original = httpx.AsyncClient
    late = "httpcore.hypo_test_transport"

    def create_http(*args, **kwargs):
        logging.getLogger(late)
        return original(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", create_http)
    client = TelegramBotClient(BOT_TOKEN)
    try:
        for name in (*names, late):
            logging.getLogger(name).warning("Request to /bot%s/sendMessage", BOT_TOKEN)
        assert BOT_TOKEN not in caplog.text
        assert [record.getMessage() for record in caplog.records] == [
            "Request to /[已隐藏]/sendMessage"] * 5
    finally:
        await client.aclose()


async def test_send_notify_topics_whitelist_attachments_and_durable_idempotency(telegram_settings, tmp_path):
    make, _, _, files = telegram_settings
    (files / "chart.png").write_bytes(b"fake-png")
    (files / "notes.txt").write_bytes(b"mock notes")
    outside = tmp_path / "private.txt"
    outside.write_text("fixture outside files")
    (files / "escape.txt").symlink_to(outside)
    calls = []

    def bot(request):
        calls.append((request.url.path.split("/")[-1], request.content))
        return api_ok({"message_id": len(calls)})

    app = make(bot)
    notice = {"snd_id": "notice", "topic": "运维与邮件日志", "text": "<b>启动</b>"}
    payload = {"snd_id": "files", "place_id": f"{CHAT}:{THREAD}", "topic": "ignored", "content": [
        {"type": "text", "text": "开头\n\n" + "好" * 4100},
        {"type": "file", "path": "chart.png", "name": "figure.png", "mime": "image/png"},
        {"type": "file", "path": "notes.txt", "mime": "text/plain"},
    ]}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as http:
            assert (await http.post("/tg/v1/notify", json=notice)).status_code == 401
            assert (await http.post("/tg/v1/notify", json=dict(notice, place_id="10"), headers=AUTH)).status_code == 403
            assert (await http.post("/tg/v1/notify", json=dict(notice, topic="unknown"), headers=AUTH)).status_code == 400
            assert (await http.post("/tg/v1/notify", json=dict(notice, place_id="-20"), headers=AUTH)).status_code == 400
            caps = (await http.get("/tg/v1/capabilities", headers=AUTH)).json()
            assert caps["can_send"] and caps["can_send_file"] and caps["supports_topics"] and caps["can_send_voice"]
            for name in ("escape.txt", "../private.txt", str(outside)):
                bad = dict(payload, content=[{"type": "text", "text": "不应先发送"},
                                              {"type": "file", "path": name, "mime": "text/plain"}])
                assert (await http.post("/tg/v1/send", json=bad, headers=AUTH)).status_code == 400
            assert not calls
            assert (await http.post("/tg/v1/send", json=payload, headers=AUTH)).json() == {"channel_message_id": "1"}
            assert (await http.post("/tg/v1/notify", json=notice, headers=AUTH)).json() == {"channel_message_id": "5"}
            assert (await http.post("/tg/v1/notify", json=dict(notice, snd_id="override", topic=str(THREAD)),
                                    headers=AUTH)).status_code == 200
            override = {"snd_id": "send-override", "topic": "ops", "place_id": str(CHAT),
                        "disable_notification": False, "content": [{"type": "text", "text": "请提醒"}]}
            assert (await http.post("/tg/v1/send", json=override, headers=AUTH)).status_code == 200
            assert (await http.get("/tg/v1/health", headers=AUTH)).json()["last_sent_at"]

    assert [name for name, _ in calls] == ["sendMessage", "sendMessage", "sendPhoto", "sendDocument",
                                          "sendMessage", "sendMessage", "sendMessage"]
    assert all(json.loads(raw)["disable_notification"] for _, raw in calls[:2])
    assert b'filename="figure.png"' in calls[2][1] and b'fake-png' in calls[2][1]
    assert b'filename="notes.txt"' in calls[3][1] and b'mock notes' in calls[3][1]
    assert all(json.loads(raw)["message_thread_id"] == THREAD for _, raw in calls[4:])
    assert all(json.loads(raw)["disable_notification"] is False for _, raw in calls[4:])

    app = make(lambda _: pytest.fail("already sent"))
    (files / "chart.png").unlink()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local", headers=AUTH) as http:
            assert (await http.post("/tg/v1/send", json=payload)).json() == {"channel_message_id": "1"}
            assert (await http.get("/tg/v1/send/files")).json() == {"state": "sent", "channel_message_id": "1"}
            assert (await http.get("/tg/v1/send/fresh")).json()["state"] == "not_seen"
            assert (await http.post("/tg/v1/notify", json=dict(notice, snd_id="files"))).json() == {"channel_message_id": "1"}


async def test_send_above_advertised_text_limit_uses_original_id_and_native_chunks(telegram_settings):
    make, _, _, _ = telegram_settings
    texts = []

    def bot(request):
        assert request.url.path.endswith("/sendMessage")
        texts.append(json.loads(request.content)["text"])
        return api_ok({"message_id": len(texts)})

    app = make(bot)
    expected = "甲" * 4000 + "乙" * 4000 + "丙" * 4000
    wire = {"snd_id": "native-long", "place_id": f"{CHAT}:{THREAD}",
            "content": [{"type": "text", "text": expected}]}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local",
                                     headers=AUTH) as http:
            for _ in range(2):
                response = await http.post("/tg/v1/send", json=wire)
                assert response.status_code == 200 and response.json()["channel_message_id"] == "1"
    assert texts == [expected[:4000], expected[4000:8000], expected[8000:]]


async def test_concurrent_send_claim_and_resume_only_failed_part(telegram_settings):
    make, _, _, _ = telegram_settings
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def bot(request):
        text = json.loads(request.content)["text"]
        calls.append(text)
        if calls == ["第一段"]:
            entered.set()
            await release.wait()
        if calls == ["第一段", "第二段"]:
            return httpx.Response(429, json={"ok": False, "error_code": 429})
        return api_ok({"message_id": len(calls)})

    app = make(bot)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local", headers=AUTH) as http:
            payload = {"snd_id": "same", "place_id": str(CHAT),
                       "content": [{"type": "text", "text": "第一段"}, {"type": "text", "text": "第二段"}]}
            first = asyncio.create_task(http.post("/tg/v1/send", json=payload))
            try:
                await asyncio.wait_for(entered.wait(), timeout=2)
                retry = await http.post("/tg/v1/send", json=payload)
                status = await http.get("/tg/v1/send/same")
                assert retry.status_code == status.status_code == 503
                assert retry.json()["retryable"] is False and status.json()["retryable"] is True
            finally:
                release.set()
            for partial in (await first, await http.get("/tg/v1/send/same")):
                assert partial.status_code == 409
                assert partial.json()["code"] == "duplicate" and partial.json()["retryable"]
            assert (await http.post("/tg/v1/send", json=payload)).json() == {"channel_message_id": "1"}
    assert calls == ["第一段", "第二段", "第二段"]


async def test_ambiguous_receipt_is_not_replayed(telegram_settings, caplog):
    caplog.set_level(logging.INFO, logger="adapters.telegram")
    make, _, _, _ = telegram_settings

    def lost(request):
        raise httpx.ReadTimeout("lost Telegram receipt", request=request)

    notice = {"snd_id": "timeout", "topic": "ops", "text": "private-message-body"}
    for bot in (lost, lambda _: pytest.fail("uncertain send replayed")):
        app = make(bot)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local", headers=AUTH) as http:
                result = await http.post("/tg/v1/notify", json=notice)
                assert result.status_code == 503 and result.json()["retryable"] is False
                assert app.state.adapter._send_row("tg", "timeout") == ("unknown", None)
                status = await http.get("/tg/v1/send/timeout")
                assert status.status_code == 503 and status.json()["retryable"] is True

    assert "adapter_request route=/tg/v1/notify snd_id=timeout topic=ops" in caplog.text
    assert "bot_api method=sendMessage snd_id=timeout http_status=None api_code=None error=ReadTimeout" in caplog.text
    assert "delivery_unknown snd_id=timeout phase=sending next_action=query_send_status" in caplog.text
    assert "adapter_receipt route=/tg/v1/send/{snd_id} snd_id=timeout topic=- http_status=503" in caplog.text
    assert notice["text"] not in caplog.text and BOT_TOKEN not in caplog.text


@pytest.mark.parametrize(("edit_reply", "message_id"), [
    ("message is not modified", "71"),
    ("message to edit not found", "72"),
])
async def test_unknown_edit_recovers_after_cooldown_and_restart(
        telegram_settings, monkeypatch, edit_reply, message_id):
    make, _, _, _ = telegram_settings
    instant = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr("adapters.telegram.service.now", lambda: instant)
    calls = []

    def bot(request):
        method = request.url.path.rsplit("/", 1)[1]
        calls.append(method)
        if len(calls) == 1:
            raise httpx.ReadTimeout("lost edit receipt", request=request)
        if method == "editMessageText":
            assert json.loads(request.content)["message_id"] == 71
            return httpx.Response(400, json={"ok": False, "description": edit_reply})
        assert method == "sendMessage"
        return api_ok({"message_id": 72})

    notice = {"snd_id": "retry-edit", "topic": "ops", "text": "ops", "edit_message_id": "71"}
    for elapsed in (0, 299, 1):
        instant += timedelta(seconds=elapsed)
        app = make(bot)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local", headers=AUTH,
        ) as http:
            response = await http.post("/tg/v1/notify", json=notice)
            if elapsed != 1:
                assert response.status_code == 503 and response.json()["retryable"] is True
                assert response.json()["retry_after_s"] == (300 if elapsed == 0 else 1)
                assert calls == ["editMessageText"]
                status = await http.get("/tg/v1/send/retry-edit")
                assert status.status_code == 503 and status.json()["retryable"] is True
            else:
                assert response.json() == {"channel_message_id": message_id}
                assert (await http.post("/tg/v1/notify", json=notice)).json() == response.json()
    assert calls == ["editMessageText", "editMessageText"] + (["sendMessage"] if message_id == "72" else [])


@pytest.mark.parametrize("legacy", [False, True])
async def test_unknown_edit_fallback_never_sends_again_with_the_same_id(telegram_settings, monkeypatch, legacy):
    make, _, _, _ = telegram_settings
    instant = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr("adapters.telegram.service.now", lambda: instant)
    calls = []

    def bot(request):
        method = request.url.path.rsplit("/", 1)[1]
        calls.append(method)
        if method == "editMessageText":
            return httpx.Response(400, json={"ok": False, "description": "message to edit not found"})
        if calls.count("sendMessage") == 1:
            raise httpx.ReadTimeout("lost fallback receipt", request=request)
        return api_ok({"message_id": 73})

    notice = {"snd_id": "fallback-edit", "topic": "ops", "text": "ops", "edit_message_id": "71"}
    app = make(bot)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local", headers=AUTH,
    ) as http:
        response = await http.post("/tg/v1/notify", json=notice)
        assert response.status_code == 503 and response.json()["retryable"] is False
        if legacy:
            app.state.adapter.store.db.execute("UPDATE tg_sends SET sent_at=NULL WHERE snd_id=?", (notice["snd_id"],))

    instant += timedelta(seconds=301)
    app = make(bot)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local", headers=AUTH,
    ) as http:
        response = await http.post("/tg/v1/notify", json=notice)
        if legacy:
            assert response.status_code == 503 and response.json()["retry_after_s"] == 300
            instant += timedelta(seconds=301)
            response = await http.post("/tg/v1/notify", json=notice)
        assert response.status_code == 503 and response.json()["retryable"] is legacy
        assert "新的发送编号" in response.json()["message"]
        assert calls == ["editMessageText", "sendMessage"] + (["editMessageText"] if legacy else [])
        fresh = await http.post("/tg/v1/notify", json=dict(notice, snd_id="fresh", edit_message_id=None))
        assert fresh.json() == {"channel_message_id": "73"}


@pytest.mark.parametrize("failure", [asyncio.CancelledError, RuntimeError])
async def test_unexpected_send_interruptions_leave_unknown(telegram_settings, failure):
    make, _, _, _ = telegram_settings

    def bot(_):
        raise failure()

    app = make(bot)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local", headers=AUTH) as http:
            notice = {"snd_id": "interrupted", "topic": "ops", "text": "ops"}
            with pytest.raises(failure):
                await http.post("/tg/v1/notify", json=notice)
            assert app.state.adapter._send_row("tg", "interrupted") == ("unknown", None)
            result = await http.post("/tg/v1/notify", json=notice)
            assert result.status_code == 503 and result.json()["retryable"] is False


async def test_restart_marks_sending_unknown_and_core_keeps_it_unknown(telegram_settings, ctx, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="adapters.telegram")
    make, _, cfg, _ = telegram_settings
    app = make(lambda _: pytest.fail("uncertain send replayed"))
    request = SendRequest(id="snd_interrupted", trace_id="system", from_node="core", kind="say",
                          target=PlaceTarget(place=f"tg:{CHAT}"), content_hash="test",
                          content=[SendContent(type="text", text="ops")], status="unknown", attempts=1)
    async with app.router.lifespan_context(app):
        app.state.adapter.store.db.execute("INSERT INTO tg_sends VALUES (?,?,?,NULL,'sending',NULL,NULL)",
                                           ("tg", request.id, str(CHAT)))
    app = make(lambda _: pytest.fail("uncertain send replayed"))
    async with app.router.lifespan_context(app):
        assert app.state.adapter._send_row("tg", request.id) == ("unknown", None)
        monkeypatch.setattr(ctx.config.current.channels, "channels", [Channel(**cfg)])
        monkeypatch.setattr(ctx.config.current.runtime, "retries", 0)
        ctx.store.sends.put(request)
        ctx.store.set_send_route(request.id, f"tg:{CHAT}")
        await ctx.http.aclose()
        ctx.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app))
        await ctx.outbound.reconcile()
        saved = ctx.store.sends.require(request.id)
        assert saved.status == "unknown" and saved.attempts == 1
        assert saved.last_error.code == "unavailable" and saved.last_error.retryable
        assert "delivery_status snd_id=snd_interrupted state=unknown" in caplog.text
        assert "adapter_receipt route=/tg/v1/send/{snd_id} snd_id=snd_interrupted topic=- http_status=503" in caplog.text
        assert "bot_api method=send" not in caplog.text


async def test_image_mimes_and_rejected_photo_document_fallback(telegram_settings):
    make, _, _, files = telegram_settings
    (files / "attachment").write_bytes(b"file contents")
    calls = []

    def bot(request):
        method = request.url.path.split("/")[-1]
        calls.append((method, request.content))
        if method == "sendPhoto" and b'filename="preview.webp"' in request.content:
            return httpx.Response(400, json={"ok": False, "description": "PHOTO_INVALID_DIMENSIONS"})
        return api_ok({"message_id": len(calls)})

    app = make(bot)
    payload = {"snd_id": "images", "place_id": f"{CHAT}:{THREAD}", "content": [
        {"type": "file", "path": "attachment", "name": name, "mime": mime}
        for name, mime in (("vector.svg", "image/svg+xml"), ("preview.webp", "image/webp"),
                           ("photo.jpg", "image/jpeg"))
    ]}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local", headers=AUTH) as http:
            for _ in range(2):
                assert (await http.post("/tg/v1/send", json=payload)).json() == {"channel_message_id": "1"}
    assert [method for method, _ in calls] == ["sendDocument", "sendPhoto", "sendDocument", "sendPhoto"]
    assert b'filename="preview.webp"' in calls[2][1] and b"Content-Type: image/webp" in calls[2][1]
    assert str(THREAD).encode() in calls[2][1] and b"file contents" in calls[2][1]


async def test_polling_commits_queue_and_offset_together_and_retries_push(telegram_settings):
    make, _, _, _ = telegram_settings
    polls, posts = [], []
    updates = [message(4, message_thread_id=THREAD), message(7, chat={"id": 312}), message(5),
               {"update_id": 9, "edited_message": message()["message"]}, message(6, date="invalid")]

    def bot(request):
        poll = json.loads(request.content)
        polls.append(poll)
        return api_ok(updates if not poll["offset"] else [])

    def core(request):
        assert request.url.path == "/v1/channels/tg/events" and request.headers["Authorization"] == AUTH["Authorization"]
        posts.append(json.loads(request.content)["events"])
        if len(posts) == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"accepted": [event["dedup_key"] for event in posts[-1]]})

    app = make(bot, core)
    adapter = app.state.adapter
    async with app.router.lifespan_context(app):
        adapter.store.db.execute("""CREATE TRIGGER stop_queue BEFORE INSERT ON pending
            WHEN NEW.dedup_key LIKE '%:35' BEGIN SELECT RAISE(ABORT, 'queue unavailable'); END""")
        with pytest.raises(sqlite3.IntegrityError):
            await adapter.poll_once("tg")
        assert adapter.offset("tg") == 0 and not adapter.store.pending("tg")
        adapter.store.db.execute("DROP TRIGGER stop_queue")
        with pytest.raises(AgentError):
            await adapter.poll_once("tg")
        assert adapter.offset("tg") == 10 and len(adapter.store.pending("tg")) == 2
        assert not adapter.health("tg").ok
        await adapter.poll_once("tg")
        assert len(posts) == 1 and not adapter.health("tg").ok

    app = make(bot, core)
    adapter = app.state.adapter
    async with app.router.lifespan_context(app):
        await adapter.poll_once()
        assert adapter.health("tg").ok and adapter.health("tg").last_received_at
        assert not adapter.store.pending("tg")
    assert [poll["offset"] for poll in polls] == [0, 0, 10, 10]
    assert posts[0] == posts[1]
    assert posts[0][0]["place"]["title"] == "Telegram · 运维与邮件日志"


async def test_polling_resolves_and_caches_actual_bot_username(telegram_settings):
    make, _, _, _ = telegram_settings
    methods, events = [], []

    def bot(request):
        method = request.url.path.split("/")[-1]
        methods.append(method)
        if method == "getMe":
            return api_ok({"username": "live_bot", "id": 211})
        update_id = json.loads(request.content)["offset"] or 1
        chat = {"id": -20, "type": "group"}
        if update_id == 1:
            reply = {"message_id": 42, "text": "给用户的卡片", "from": {"id": 211, "is_bot": True}}
            return api_ok([message(update_id, chat=chat, text="看到了", reply_to_message=reply)])
        return api_ok([message(update_id, chat=chat, text="@live_bot")])

    def core(request):
        posted = json.loads(request.content)["events"]
        events.extend(posted)
        return httpx.Response(200, json={"accepted": [event["dedup_key"] for event in posted]})

    app = make(bot, core)
    async with app.router.lifespan_context(app):
        await app.state.adapter.poll_once("tg")
        await app.state.adapter.poll_once("tg")
    assert methods == ["getUpdates", "getMe", "getUpdates"]
    assert len(events) == 2 and all(event["mentions_assistant"] for event in events)
    assert events[0]["content"][0]["text"] == "[引用前文：给用户的卡片]\n看到了"


@pytest.mark.parametrize("rich", [True, False])
async def test_polling_routes_agenda_shortcuts_and_callbacks_without_entering_core_judgment(
        telegram_settings, monkeypatch, rich):
    make, binding, _, _ = telegram_settings
    monkeypatch.setenv("HYPO_CONSOLE_TOKEN", "synthetic-console-token")
    binding["agenda"] = {"enabled": True, "topic": "ops", "owner_user_id": 55, "rich_messages": rich}
    today = "2026-11-23"
    posted, methods, archived, cards = [], [], [], {}
    updates = [message(1, message_thread_id=THREAD, text="日程"),
               message(2, message_thread_id=THREAD, text="最近日程"),
               message(3, message_thread_id=THREAD, text="刷新日程", **{"from": {"id": 56}}),
               message(4, message_thread_id=THREAD, text="仍走 Core"),
               message(5, message_thread_id=THREAD + 1, text="今日日程")]

    def bot(request):
        method = request.url.path.rsplit("/", 1)[1]
        body = json.loads(request.content)
        methods.append(method)
        if method == "getUpdates":
            return api_ok(list(updates))
        if method == "answerCallbackQuery":
            assert body["callback_query_id"] == "q-week"
            return api_ok(True)
        if method == "editMessageText":
            message_id = body["message_id"]
        else:
            assert method == ("sendRichMessage" if rich else "sendMessage")
            assert body["message_thread_id"] == THREAD
            message_id = len(cards) + 50
        cards[message_id] = body
        return api_ok({"message_id": message_id, "chat": {"id": CHAT}, "message_thread_id": THREAD,
                       **({"rich_message": body["rich_message"]} if rich else {})})

    def works(request):
        assert request.method == "GET" and request.url.path == "/api/state"
        return httpx.Response(200, json={"csrf": "test", "revision": 19, "data": {
            "tasks": [{"id": "demo", "title": "本地模拟安排", "date": today, "done": False, "sub": []}],
            "events": [], "deadlines": [], "settings": {}, "subtasks": {},
        }})

    def core(request):
        body = json.loads(request.content)
        if request.url.path == "/v1/console/ops-events":
            assert request.headers["authorization"] == "Bearer synthetic-console-token"
            assert request.extensions["timeout"]["read"] == 15.0
            assert request.extensions["timeout"]["connect"] == 3.0
            archived.append(body)
            return httpx.Response(200, json={"evt_id": "evt_test", "bat_id": "bat_test"})
        assert request.url.path == "/v1/channels/tg/events"
        posted.extend(body["events"])
        return httpx.Response(200, json={"accepted": [event["dedup_key"] for event in body["events"]]})

    app = make(bot, core, works=works)
    adapter = app.state.adapter
    controller = adapter.agendas["tg"]
    controller.clock = lambda: datetime(2026, 11, 23, 11, tzinfo=TZ)
    async with app.router.lifespan_context(app):
        await adapter.poll_once("tg")
        assert adapter.offset("tg") == 6
        assert len(cards) == 2
        assert [len(row) for row in cards[51]["reply_markup"]["inline_keyboard"]] == [4, 3, 2]
        back = cards[51]["reply_markup"]["inline_keyboard"][2][0]["callback_data"]
        updates[:] = [{"update_id": 6, "callback_query": {"id": "q-week", "data": back, "from": {"id": 55},
            "message": {"message_id": 51, "chat": {"id": CHAT}, "message_thread_id": THREAD}}}]
        if not rich:
            # The first card can still open a numbered detail after a new card becomes active.
            updates.append(message(7, message_thread_id=THREAD, text="详情 1", reply_to_message={"message_id": 50}))
        await adapter.poll_once("tg")
        await controller._flush_archive()
        assert adapter.offset("tg") == (7 if rich else 8)
        assert controller.store.live(controller.scope, today).message_id == 51
        assert len(cards[51]["reply_markup"]["inline_keyboard"]) == 2
        if not rich:
            assert "本地模拟安排" in cards[50]["text"]
            assert len(cards[50]["reply_markup"]["inline_keyboard"]) == 3
    assert "answerCallbackQuery" in methods and "editMessageText" in methods
    assert [event["content"][0]["text"] for event in posted] == ["仍走 Core", "今日日程"]
    assert len(archived) == 2 and all("本地模拟安排" in record["text"] for record in archived)
    assert all(record["severity"] == "notice" for record in archived)


async def test_lifespan_runs_agenda_scheduler_alongside_long_poll(telegram_settings):
    make, binding, _, _ = telegram_settings
    binding["agenda"] = {"enabled": True, "topic": "ops", "owner_user_id": 55, "core_archive_enabled": False}
    polling = asyncio.Event()
    delivered = asyncio.Event()

    async def bot(request):
        method = request.url.path.rsplit("/", 1)[1]
        if method == "getUpdates":
            polling.set()
            await asyncio.Future()
        assert method == "sendRichMessage" and polling.is_set()
        rich = json.loads(request.content)["rich_message"]
        delivered.set()
        return api_ok({"message_id": 1, "chat": {"id": CHAT}, "message_thread_id": THREAD, "rich_message": rich})

    async def works(request):
        await polling.wait()
        return httpx.Response(200, json={"csrf": "test", "revision": 19, "data": {
            "tasks": [], "events": [], "deadlines": [], "settings": {}, "subtasks": {},
        }})

    app = make(bot, works=works, run_loop=True)
    controller = app.state.adapter.agendas["tg"]
    controller.clock = lambda: datetime(2026, 11, 23, 9, tzinfo=TZ)
    async with app.router.lifespan_context(app):
        await asyncio.wait_for(delivered.wait(), timeout=1)
        assert controller.store.live(controller.scope, "2026-11-23").message_id == 1


def test_standalone_entrypoint_forwards_config_and_port(monkeypatch, tmp_path):
    import sys
    from adapters.telegram import __main__ as cli

    paths = [str(tmp_path / name) for name in ("config", "telegram", "adapter.yaml")]
    core = "http://127.0.0.1:18430"
    monkeypatch.setattr(sys, "argv", ["telegram", "--config-dir", paths[0], "--data-dir", paths[1],
                        "--telegram-config", paths[2], "--core-url", core, "--port", "18435"])
    calls = []
    monkeypatch.setattr(cli, "configure_logging", lambda: None)
    monkeypatch.setattr(cli, "create_app", lambda *args: calls.append(args) or "app")
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kwargs: calls.append((app, kwargs)))
    cli.main()
    assert calls == [(paths[0], paths[1], core, paths[2]),
                     ("app", dict(host="127.0.0.1", port=18435, access_log=False, log_config=None, log_level="warning"))]


@pytest.mark.parametrize("endpoint", ["send", "notify"])
async def test_request_and_bot_receipt_share_id(telegram_settings, caplog, endpoint):
    make, _, _, _ = telegram_settings
    caplog.set_level(logging.INFO, logger="adapters.telegram")
    app = make(lambda _: api_ok({"message_id": 71, "text": "private-receipt"}))
    payload = dict(snd_id="snd_local", topic="ops", place_id=str(CHAT))
    if endpoint == "send":
        payload["content"] = [{"type": "text", "text": "private-body"}]
    else:
        payload["text"] = "private-body"
    async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local", headers=AUTH) as client:
        assert (await client.post(f"/tg/v1/{endpoint}", json=payload)).json() == {"channel_message_id": "71"}
        assert (await client.get("/tg/v1/send/snd_local")).json() == {"state": "sent", "channel_message_id": "71"}
    assert f"adapter_request route=/tg/v1/{endpoint} snd_id=snd_local topic=ops" in caplog.text
    assert "bot_api method=sendMessage snd_id=snd_local http_status=200 message_id=71" in caplog.text
    assert f"adapter_receipt route=/tg/v1/{endpoint} snd_id=snd_local topic=ops http_status=200" in caplog.text
    assert "state=sent message_id=71 elapsed_ms=" in caplog.text
    assert all(secret not in caplog.text for secret in ("private-body", "private-receipt", BOT_TOKEN, CHANNEL["token"]))


@pytest.mark.parametrize("enabled", [True, False])
async def test_standalone_only_polls_enabled_channels(telegram_settings, enabled):
    make, _, channel, _ = telegram_settings
    channel["enabled"] = enabled
    polling = asyncio.Event()
    stopped = asyncio.Event()

    async def bot(request):
        assert request.url.path.endswith("/getUpdates")
        polling.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    app = make(bot, run_loop=True)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local", headers=AUTH) as client:
        if enabled:
            await asyncio.wait_for(polling.wait(), timeout=1)
        else:
            await asyncio.sleep(0)
        response = await client.get("/tg/v1/capabilities")
        assert response.status_code == (200 if enabled else 503)
    assert polling.is_set() == stopped.is_set() == enabled


async def test_poll_saves_supported_media_and_keeps_text_when_download_fails(telegram_settings, tmp_path, monkeypatch):
    make, _, _, files = telegram_settings
    limit = 20 * 1024 * 1024
    fetched, downloaded, events = [], [], []
    updates = [
        message(1, text=None, caption="照片说明", photo=[
            {"file_id": "small", "file_size": 2},
            {"file_id": "good", "file_size": 10},
            {"file_id": "large", "file_size": limit + 1},
        ]),
        message(2, text=None, voice={"file_id": "voice"}),
        message(3, text=None, document={"file_id": "missing", "file_name": "资料.pdf"}),
        message(4, text=None, sticker={"file_id": "animated", "is_animated": True}),
        message(5, text=None, sticker={"file_id": "static"}),
        message(6, text=None, video={"file_id": "large_video", "file_size": limit + 1,
                                     "thumbnail": {"file_id": "thumb"}}),
    ]
    paths = {"good": "photos/image.jpg", "voice": "voice/audio.ogg",
             "static": "stickers/face.webp", "thumb": "photos/thumb.jpg"}
    content = {"image.jpg": b"\xff\xd8\xfffixture", "audio.ogg": b"OggSfixture",
               "face.webp": b"RIFF\x04\x00\x00\x00WEBP", "thumb.jpg": b"\xff\xd8\xffthumb"}

    def bot(request):
        assert request.url.host == "api.telegram.org"
        name = request.url.path.rsplit("/", 1)[-1]
        if name == "getUpdates":
            return api_ok(updates)
        if name == "getFile":
            file_id = json.loads(request.content)["file_id"]
            fetched.append(file_id)
            if file_id == "missing":
                return httpx.Response(404, json={"ok": False})
            return api_ok({"file_path": paths[file_id]})
        assert request.method == "GET" and request.url.path.startswith(f"/file/bot{BOT_TOKEN}/")
        assert request.headers["accept-encoding"] == "identity"
        downloaded.append(name)
        return httpx.Response(200, content=content[name], headers={"content-type": "application/octet-stream"})

    def core(request):
        events.extend(json.loads(request.content)["events"])
        return httpx.Response(200, json={"accepted": [event["dedup_key"] for event in events]})

    # The adapter may start from a different working directory than Core.
    cwd = tmp_path / "launcher"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    app = make(bot, core)
    async with app.router.lifespan_context(app):
        await app.state.adapter.poll_once("tg")
        assert app.state.adapter.offset("tg") == 7
    assert app.state.adapter.files_root.samefile(files)
    assert not (cwd / "files").exists()
    assert fetched == ["good", "voice", "missing", "static", "thumb"]
    assert downloaded == list(content)
    assert [len(event["content"]) for event in events] == [2, 2, 1, 1, 2, 2]
    assert events[0]["content"][0]["text"] == "照片说明\n[图片]"
    assert events[2]["content"][0]["text"] == "[文件：资料.pdf]\n[附件未保存：HTTP 404，可补取 file_id=missing]"
    attachments = [events[i]["content"][1] for i in (0, 1, 4, 5)]
    assert [part["type"] for part in attachments] == ["image", "voice", "image", "image"]
    assert [part["mime"] for part in attachments] == ["image/jpeg", "audio/ogg", "image/webp", "image/jpeg"]
    assert [(files / part["path"]).read_bytes() for part in attachments] == list(content.values())



async def test_transient_media_failure_does_not_advance_offset_and_recovers_on_retry(telegram_settings):
    make, _, _, files = telegram_settings
    attempts = 0
    events = []
    updates = [message(1, text=None, caption="重试照片", photo=[{"file_id": "flaky", "file_size": 12}])]

    def bot(request):
        nonlocal attempts
        name = request.url.path.rsplit("/", 1)[-1]
        if name == "getUpdates":
            offset = json.loads(request.content)["offset"]
            return api_ok(updates if offset == 0 else [])
        if name == "getFile":
            attempts += 1
            if attempts == 1:
                return httpx.Response(429, json={"ok": False, "error_code": 429, "parameters": {"retry_after": 1}})
            return api_ok({"file_path": "photos/recovered.jpg"})
        return httpx.Response(200, content=b"\xff\xd8\xffrecovered", headers={"content-type": "image/jpeg"})

    def core(request):
        posted = json.loads(request.content)["events"]
        events.extend(posted)
        return httpx.Response(200, json={"accepted": [event["dedup_key"] for event in posted]})

    app = make(bot, core)
    async with app.router.lifespan_context(app):
        with pytest.raises(TelegramError):
            await app.state.adapter.poll_once("tg")
        assert app.state.adapter.offset("tg") == 0
        assert events == []
        await app.state.adapter.poll_once("tg")
        assert app.state.adapter.offset("tg") == 2
    assert len(events) == 1 and len(events[0]["content"]) == 2
    assert (files / events[0]["content"][1]["path"]).read_bytes() == b"\xff\xd8\xffrecovered"


async def test_send_renders_markdown_as_html_preserves_plain_and_honors_verbatim(telegram_settings):
    from hypo_agent.outbound.telegram_html import utf16_len
    from xml.etree.ElementTree import fromstring

    def assert_valid_telegram_html(markup):
        root = fromstring(f"<root>{markup}</root>")
        for element in root.iter():
            assert element.tag in {"root", "b", "i", "s", "u", "code", "pre", "a", "blockquote"}
            if element.tag == "a":
                assert element.attrib["href"].startswith(("http://", "https://"))
            if element.tag in {"b", "i", "s", "a"}:
                assert element.find(".//code") is None
            if element.tag == "blockquote":
                assert element.find(".//blockquote") is None and element.find(".//pre") is None

    make, _, _, _ = telegram_settings
    calls = []

    def bot(request):
        data = json.loads(request.content)
        calls.append(data)
        return api_ok({"message_id": len(calls)})

    md_text = "\n".join([
        "### 1. 推荐技术路线",
        "- **方案**：运行 `ha_xiaomi_home` 集成",
        "  - 查看 [官方仓库](https://example.com/repo?a=1&b=2)",
        "",
        "```python",
        "x = 1 < 2",
        "```",
    ])
    plain_text = "在的，想聊点啥直接说～"
    verbatim_text = "  **照原样**  "
    long_md = "\n\n".join(
        f"### 第 {i} 节\n- **结论 {i}**：检查 `mod_{i}` 状态。" + ("说明内容。" * 45)
        for i in range(1, 25)
    )

    app = make(bot)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local", headers=AUTH
    ) as http:
        assert (await http.post("/tg/v1/send", json={
            "snd_id": "snd_md_1", "place_id": str(CHAT), "content": [{"type": "text", "text": md_text}],
        })).status_code == 200
        assert (await http.post("/tg/v1/send", json={
            "snd_id": "snd_plain_1", "place_id": str(CHAT), "content": [{"type": "text", "text": plain_text}],
        })).status_code == 200
        assert (await http.post("/tg/v1/send", json={
            "snd_id": "snd_comms_verbatim_test", "place_id": str(CHAT),
            "content": [{"type": "text", "text": verbatim_text}],
        })).status_code == 200
        assert (await http.post("/tg/v1/send", json={
            "snd_id": "snd_md_long", "place_id": str(CHAT), "content": [{"type": "text", "text": long_md}],
        })).status_code == 200

    assert len(calls) >= 5
    md_call, plain_call, verbatim_call, *long_calls = calls
    assert md_call["parse_mode"] == "HTML"
    assert "### " not in md_call["text"] and "**" not in md_call["text"]
    assert "<b>1. 推荐技术路线</b>" in md_call["text"]
    assert "<code>ha_xiaomi_home</code>" in md_call["text"]
    assert '<a href="https://example.com/repo?a=1&amp;b=2">官方仓库</a>' in md_call["text"]
    assert '<pre><code class="language-python">x = 1 &lt; 2</code></pre>' in md_call["text"]
    assert "• <b>方案</b>" in md_call["text"] and "  ◦ 查看" in md_call["text"]
    assert_valid_telegram_html(md_call["text"])

    assert "parse_mode" not in plain_call and plain_call["text"] == plain_text
    assert "parse_mode" not in verbatim_call and verbatim_call["text"] == verbatim_text

    assert len(long_calls) >= 2
    for chunk in long_calls:
        assert chunk.get("parse_mode") == "HTML"
        assert utf16_len(chunk["text"]) <= 4000
        assert_valid_telegram_html(chunk["text"])


async def test_pool_rotation_waits_for_active_requests_and_does_not_retry_reads(caplog):
    entered, release = asyncio.Event(), asyncio.Event()
    errors = iter([httpx.ConnectError, httpx.PoolTimeout, httpx.ConnectError, httpx.ReadTimeout])
    calls = []

    async def bot(request):
        calls.append(request.url.path.rsplit("/", 1)[1])
        if calls[-1] == "getUpdates":
            entered.set()
            await release.wait()
            return api_ok([])
        if calls[-1] == "getMe":
            return api_ok({"id": 8})
        raise next(errors)(f"TLS private {request.url}", request=request)

    client = TelegramBotClient(BOT_TOKEN, transport=httpx.MockTransport(bot))
    old = client._http
    pending = asyncio.create_task(client.get_updates(0, 1))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        for _ in range(3):
            with pytest.raises(TelegramError) as failed:
                await client.send_message(CHAT, "消息")
            assert not failed.value.ambiguous
        assert client._http is not old and not old.is_closed and not client._http.trust_env
        release.set()
        assert await pending == [] and old.is_closed
        with pytest.raises(TelegramError) as unknown:
            await client.send_message(CHAT, "消息")
        assert unknown.value.ambiguous and calls.count("sendMessage") == 4
        assert await client.get_me() == {"id": 8}
        assert "proxy_enabled=False error=TLS" in caplog.text
        assert "private" not in caplog.text and BOT_TOKEN not in caplog.text
    finally:
        release.set()
        await pending
        await client.aclose()


async def test_failed_main_media_commits_prefix_then_recovers_queue_even_after_restart(telegram_settings):
    make, _, _, _ = telegram_settings
    updates = [message(1), message(2, text=None, caption="原文", document={"file_id": "lost"}),
               message(3, video={"file_id": "movie", "thumbnail": {"file_id": "thumb"}}), message(4)]
    events, fetched = [], []

    def bot(request):
        if request.url.path.endswith("/getUpdates"):
            offset = json.loads(request.content)["offset"]
            return api_ok([u for u in updates if u["update_id"] >= offset])
        if request.url.path.endswith("/getFile"):
            file_id = json.loads(request.content)["file_id"]
            fetched.append(file_id)
            if file_id == "movie":
                return api_ok({"file_path": "video/movie.mp4"})
            return httpx.Response(503, json={"ok": False})
        return httpx.Response(200, content=b"MP4", headers={"content-type": "video/mp4"})

    def core(request):
        batch = json.loads(request.content)["events"]
        events.extend(batch)
        return httpx.Response(200, json={"accepted": [row["dedup_key"] for row in batch]})

    app = make(bot, core)
    async with app.router.lifespan_context(app):
        with pytest.raises(TelegramError):
            await app.state.adapter.poll_once("tg")
        assert app.state.adapter.offset("tg") == 2 and len(events) == 1
    app = make(bot, core)
    async with app.router.lifespan_context(app):
        await app.state.adapter.poll_once("tg")
        assert app.state.adapter.offset("tg") == 5
    assert fetched == ["lost", "lost", "movie", "thumb"]
    assert len(events) == 4 and events[2]["content"][1]["mime"] == "video/mp4"
    assert all(word in events[1]["content"][0]["text"] for word in ("原文", "file_id=lost", "HTTP 503"))


async def test_reply_edit_and_recall_use_original_receipt_and_require_single_message(telegram_settings):
    make, _, _, _ = telegram_settings
    calls = []

    def bot(request):
        method = request.url.path.rsplit("/", 1)[1]
        data = json.loads(request.content)
        calls.append((method, data))
        return api_ok(True if method == "deleteMessage" else {"message_id": data.get("message_id", len(calls))})

    app = make(bot)
    body = {"snd_id": "one", "place_id": f"{CHAT}:{THREAD}", "reply_to": "99",
            "content": [{"type": "text", "text": "原文"}]}
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local", headers=AUTH
    ) as http:
        assert (await http.post("/tg/v1/send", json=body)).status_code == 200
        assert calls[0][1]["reply_parameters"] == {"message_id": 99, "allow_sending_without_reply": True}
        assert calls[0][1]["message_thread_id"] == THREAD
        for reply in ("1", f"tg:{CHAT}:1", "tg:-20:1"):
            bad = dict(body, snd_id="bad", place_id=str(CHAT), reply_to=reply)
            assert (await http.post("/tg/v1/send", json=bad)).status_code == 400
        assert (await http.patch("/tg/v1/send/one", json={"text": "更正"})).status_code == 200
        assert calls[-1] == ("editMessageText", {"message_id": 1, "chat_id": CHAT, "text": "更正"})
        assert (await http.patch("/tg/v1/send/one", json={"text": "😀" * 2049})).status_code == 400
        notice = dict(snd_id="edit", text="长" * 5000, edit_message_id="1")
        assert (await http.post("/tg/v1/notify", json=notice)).status_code == 400
        for _ in range(2):
            assert (await http.delete("/tg/v1/send/one")).status_code == 200
        assert (await http.post("/tg/v1/send", json=body)).json()["channel_message_id"] == "1"
        assert len(calls) == 3 and calls[-1] == ("deleteMessage", {"message_id": 1, "chat_id": CHAT})
        long = dict(body, snd_id="many", content=[{"type": "text", "text": "字" * 4200}])
        assert (await http.post("/tg/v1/send", json=long)).status_code == 200
        assert calls[-2][1]["reply_parameters"] == {"message_id": 99, "allow_sending_without_reply": True} and "reply_parameters" not in calls[-1][1]
        assert (await http.delete("/tg/v1/send/many")).status_code == 400
        assert (await http.patch("/tg/v1/send/many", json={"text": "更正"})).status_code == 400
        assert len(calls) == 5


async def test_native_media_caption_and_topic_failure(telegram_settings):
    make, _, _, files = telegram_settings
    (files / "fixture").write_bytes(b"example")
    calls = []

    def bot(request):
        method = request.url.path.rsplit("/", 1)[1]
        calls.append((method, request.content))
        if method == "sendPhoto":
            return httpx.Response(400, json={"ok": False, "description": "Bad Request: message thread not found"})
        return api_ok({"message_id": len(calls)})

    app = make(bot)
    part = dict(type="file", path="fixture")
    body = {"snd_id": "media", "place_id": f"{CHAT}:{THREAD}", "reply_to": "91", "content": [
        dict(part, mime="audio/ogg", text="😀" * 512 + "余文"), dict(part, mime="video/mp4", text="短说明"),
        dict(part, mime="video/x-matroska")]}
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local", headers=AUTH
    ) as http:
        assert (await http.post("/tg/v1/send", json=body)).status_code == 200
        assert [m for m, _ in calls] == ["sendVoice", "sendMessage", "sendVideo", "sendDocument"]
        assert b'reply_parameters' in calls[0][1] and ("😀" * 512).encode() in calls[0][1]
        assert all(b'reply_parameters' not in data for _, data in calls[1:])
        assert json.loads(calls[1][1])["text"] == "余文" and "短说明".encode() in calls[2][1]
        pair = dict(body, snd_id="paired", content=[dict(type="text", text="视频说明"), dict(part, mime="video/mp4")])
        assert (await http.post("/tg/v1/send", json=pair)).status_code == 200
        assert len(calls) == 5 and calls[-1][0] == "sendVideo" and "视频说明".encode() in calls[-1][1]
        photo = dict(body, snd_id="photo", content=[dict(part, mime="image/jpeg")])
        response = await http.post("/tg/v1/send", json=photo)
        assert response.status_code == 400 and "话题" in response.json()["message"]
        assert calls[-1][0] == "sendPhoto"


def test_plain_html_expands_safe_links_once():
    from adapters.telegram.client import _plain_html

    source = ('<a href="https://a.test/?a=1&amp;b=2"><b>正文</b></a>'
              '<a href="https://b.test">https://b.test</a><a href="javascript:bad">标签</a>')
    assert _plain_html(source) == "正文（https://a.test/?a=1&b=2）https://b.test标签"


async def test_callback_ack_failure_does_not_block_works_or_card_edit(telegram_settings):
    from adapters.telegram.works_undo import handle_works_undo

    make, binding, _, _ = telegram_settings
    binding["works_undo"] = {"owner_user_id": 55, "unix_socket": "unused"}
    calls = []

    def bot(request):
        method = request.url.path.rsplit("/", 1)[1]
        calls.append(method)
        if method == "answerCallbackQuery":
            return httpx.Response(400, json={"ok": False})
        data = json.loads(request.content)
        assert data["text"] == "安排\n已撤销" and data["reply_markup"]["inline_keyboard"] == []
        return api_ok({"message_id": 10})

    def works(request):
        calls.append("undo")
        return httpx.Response(200, json={"opId": "op_test_1"})

    app = make(bot)
    adapter = app.state.adapter
    adapter.works_undo_transport = httpx.MockTransport(works)
    token = "works_undo:op_test_1"
    markup = {"inline_keyboard": [[{"text": "撤销", "callback_data": token}]]}
    query = {"id": "cb", "from": {"id": 55}, "data": token,
             "message": {"chat": {"id": CHAT}, "message_id": 10, "text": "安排", "reply_markup": markup}}
    async with app.router.lifespan_context(app):
        await handle_works_undo(adapter, "tg", query)
    assert calls == ["answerCallbackQuery", "undo", "editMessageText"]


def test_partial_works_undo_does_not_hide_unconfirmed_paths(tmp_path, monkeypatch):
    from adapters.readonly_real import ReadError
    from adapters.readonly_real.config import Settings
    from adapters.readonly_real.tests.test_works_read_write import FakeWorksServer
    from adapters.readonly_real.works import Works
    from adapters.readonly_real.works_write import SubtaskUpsertArgs, UndoArgs

    works = Works(Settings(works_origin="http://works.example.test"), state_dir=tmp_path,
                  transport=httpx.MockTransport(FakeWorksServer()))
    created = works.upsert_subtask(SubtaskUpsertArgs(task_id="t_open_plain", text="初稿"))
    op_id = created["opId"]

    def partial(payload, state):
        assert len(payload["changes"]) > 1
        return {"applied": [payload["changes"][0]["path"]], "conflicts": []}

    with monkeypatch.context() as patch:
        patch.setattr(works, "put_changes", partial)
        with pytest.raises(ReadError) as error:
            works.undo(UndoArgs(op_id=op_id))
        assert error.value.details["opId"] == op_id
    assert not works.undo(UndoArgs(op_id=op_id))["already_undone"]


async def test_poll_backoff_caps_and_resets_on_recovery(telegram_settings, monkeypatch):
    make, _, _, _ = telegram_settings
    app = make(lambda _: pytest.fail("unexpected network call"))
    adapter = app.state.adapter
    delays = []

    async def poll(*args, **kwargs):
        if len(delays) != 7:
            raise TelegramError("offline", category="ConnectError")

    async def sleep(delay):
        delays.append(delay)
        if len(delays) == 9:
            raise asyncio.CancelledError

    async with app.router.lifespan_context(app):
        with monkeypatch.context() as patch:
            patch.setattr(adapter, "poll_once", poll)
            patch.setattr(asyncio, "sleep", sleep)
            with pytest.raises(asyncio.CancelledError):
                await adapter._poll_channel("tg")
    assert delays == [1, 2, 4, 8, 16, 30, 30, 1, 1]


async def test_legacy_partial_media_keeps_original_part_numbers(telegram_settings):
    make, _, _, files = telegram_settings
    (files / "video").write_bytes(b"fixture")
    calls = []

    def bot(request):
        calls.append(request.url.path.rsplit("/", 1)[1])
        if len(calls) == 2:
            return httpx.Response(429, json={"ok": False})
        return api_ok({"message_id": len(calls)})

    app = make(bot)
    body = {"snd_id": "legacy", "place_id": str(CHAT), "content": [
        {"type": "text", "text": "已发送的说明"}, {"type": "file", "path": "video", "mime": "video/mp4"}]}
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local", headers=AUTH
    ) as http:
        from unittest.mock import patch
        with patch("adapters.telegram.service.media_method", return_value="send_document"):
            assert (await http.post("/tg/v1/send", json=body)).status_code == 409
        app.state.adapter.store.db.execute("UPDATE tg_send_progress SET kind=NULL WHERE snd_id='legacy'")
        assert (await http.post("/tg/v1/send", json=body)).json() == {"channel_message_id": "1"}
        assert calls == ["sendMessage", "sendDocument", "sendVideo"]


@pytest.mark.parametrize("existing_unknown", [False, True])
async def test_ops_unknown_stops_adapter_requests_across_restart(telegram_settings, tmp_path, caplog, existing_unknown):
    import hashlib
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    from hypo_agent.ops_notify import OpsNotifier

    make, _, _, _ = telegram_settings
    calls = []

    def lost(request):
        calls.append("bot")
        raise httpx.ReadTimeout("lost receipt", request=request)

    app = make(lost)

    async def observed(scope, receive, send):
        calls.append(scope["path"])
        await app(scope, receive, send)

    message = dict(severity="info", topic="ops", dedup_key="uncertain", html_text="通知", plain_text="通知")
    async with app.router.lifespan_context(app):
        if existing_unknown:
            snd_id = "snd_ops_" + hashlib.sha256(message["dedup_key"].encode()).hexdigest()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local",
                                         headers=AUTH) as http:
                response = await http.post("/tg/v1/notify", json={"snd_id": snd_id, "text": "通知", "topic": "ops"})
                assert response.status_code == 503
                assert app.state.adapter._send_row("tg", snd_id) == ("unknown", None)
        for attempt in range(3):
            notifier = OpsNotifier(config_dir=tmp_path, ledger_path=tmp_path / "ledger.db", env={},
                                   transport=httpx.ASGITransport(app=observed))
            notifier._post_core = AsyncMock(return_value=SimpleNamespace(alerted=False) if attempt else None)
            result = await notifier.deliver(**message)
            assert result.core_ok == bool(attempt)
            assert not result.tg_ok and result.tg_message_id is None
    assert calls == (["bot", "/tg/v1/notify"] if existing_unknown else ["/tg/v1/notify", "bot"])
    assert "需人工核对" in caplog.text
