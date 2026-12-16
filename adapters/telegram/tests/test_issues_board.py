import asyncio
import json

import httpx
import pytest
import yaml

from adapters.kit import AdapterStore
from adapters.telegram import create_app
from adapters.telegram.client import TelegramBotClient, TelegramError
from adapters.telegram.issues_board import IssuesBoardSync
from hypo_agent.core import create_app as create_core
from hypo_agent.issues.service import IssueService
from hypo_agent.schema import IssueCloseArgs, IssueCreateArgs, IssueUpdateArgs


CHAT = -100001
THREAD = 31


def ok(result):
    return httpx.Response(200, json={"ok": True, "result": result})


def error(status, description):
    return httpx.Response(status, json={"ok": False, "description": description})


async def test_board_edits_same_message_after_restart_and_recreates_missing_message(tmp_path):
    path = tmp_path / "board-state"
    calls = []
    edits = iter([ok(True), error(400, "Bad Request: message to edit not found")])
    sent = iter([42, 43])

    def bot_request(request):
        method = request.url.path.rsplit("/", 1)[-1]
        calls.append((method, json.loads(request.content)))
        if method == "sendMessage":
            return ok({"message_id": next(sent)})
        if method == "editMessageText":
            return next(edits)
        assert method == "pinChatMessage"
        return ok(True)

    bot = TelegramBotClient("1000:fixture", transport=httpx.MockTransport(bot_request))
    store = AdapterStore(path)
    try:
        store.db.execute("CREATE TABLE tg_state(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        sync = IssuesBoardSync(bot, store, channel_id="tg", chat_id=CHAT, thread_id=THREAD)
        assert await asyncio.gather(sync.sync_once("待处理 0"), sync.sync_once("待处理 0")) == [42, 42]
        store.close()
        store = AdapterStore(path)
        sync = IssuesBoardSync(bot, store, channel_id="tg", chat_id=CHAT, thread_id=THREAD)
        assert await sync.sync_once("待处理 0") == 42
        assert await sync.sync_once("待处理 1") == 42
        assert await sync.sync_once("调查中 1") == 43
        assert await sync.sync_once("调查中 1") == 43
        assert [method for method, _ in calls] == [
            "sendMessage", "pinChatMessage", "editMessageText", "editMessageText", "sendMessage", "pinChatMessage",
        ]
        assert calls[0][1]["message_thread_id"] == THREAD and calls[0][1]["chat_id"] == CHAT
        assert calls[2][1]["message_id"] == calls[3][1]["message_id"] == 42
        assert calls[-1][1]["message_id"] == 43 and calls[-1][1]["disable_notification"]
    finally:
        store.close()
        await bot.aclose()


async def test_pin_retry_keeps_message_and_edit_permission_error_does_not_resend(tmp_path):
    methods = []
    pin_replies = iter([error(403, "Forbidden"), ok(True)])

    def bot_request(request):
        method = request.url.path.rsplit("/", 1)[-1]
        methods.append(method)
        if method == "sendMessage":
            return ok({"message_id": 42})
        if method == "pinChatMessage":
            return next(pin_replies)
        return error(400, "Bad Request: message can't be edited")

    bot = TelegramBotClient("1000:fixture", transport=httpx.MockTransport(bot_request))
    store = AdapterStore(tmp_path / "tg")
    try:
        store.db.execute("CREATE TABLE tg_state(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        sync = IssuesBoardSync(bot, store, channel_id="tg", chat_id=CHAT, thread_id=THREAD)
        with pytest.raises(TelegramError) as pin:
            await sync.sync_once("待处理 0")
        assert pin.value.status == 403
        assert await sync.sync_once("待处理 0") == 42
        with pytest.raises(TelegramError) as edit:
            await sync.sync_once("待处理 1")
        assert edit.value.not_editable
        assert methods == ["sendMessage", "pinChatMessage", "pinChatMessage", "editMessageText"]
    finally:
        store.close()
        await bot.aclose()


async def test_pin_400_falls_back_to_edit_only_without_retrying(tmp_path):
    methods = []

    def bot_request(request):
        method = request.url.path.rsplit("/", 1)[-1]
        methods.append(method)
        if method == "sendMessage":
            return ok({"message_id": 42})
        if method == "pinChatMessage":
            return error(400, "Bad Request: not enough rights to manage pinned messages in the chat")
        return ok(True)

    bot = TelegramBotClient("1000:fixture", transport=httpx.MockTransport(bot_request))
    store = AdapterStore(tmp_path / "tg")
    try:
        store.db.execute("CREATE TABLE tg_state(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        sync = IssuesBoardSync(bot, store, channel_id="tg", chat_id=CHAT, thread_id=THREAD)
        assert await sync.sync_once("待处理 0") == 42
        assert await sync.sync_once("待处理 1") == 42
        assert methods == ["sendMessage", "pinChatMessage", "editMessageText"]
    finally:
        store.close()
        await bot.aclose()


async def test_adapter_polls_authenticated_core_and_updates_topic(tmp_path, demo_config, monkeypatch):
    core = create_core(demo_config, tmp_path / "core")
    ctx = core.state.ctx
    issues = IssueService(ctx)
    monkeypatch.setenv("HYPO_CONSOLE_TOKEN", ctx.config.current.runtime.console_token)
    env = tmp_path / "bot.env"
    env.write_text("TELEGRAM_BOT_TOKEN=1000:fixture\n")
    settings = tmp_path / "channels.yaml"
    settings.write_text(yaml.safe_dump({"channels": [{"id": "tg", "endpoint": "http://adapter.test",
        "token": "fixture", "seen_from": "assistant", "self_account": "test-bot"}]}))
    topics = tmp_path / "topics.json"
    topics.write_text(json.dumps({"chat_id": CHAT, "topics": {
        "issues": {"thread_id": THREAD, "name": "问题与改进"},
    }}))
    telegram = tmp_path / "telegram.yaml"
    telegram.write_text(yaml.safe_dump({"channels": [{"token_env_file": str(env), "allowed_chat_ids": [CHAT],
        "topics_file": str(topics), "issues_board": {"sync_interval_s": 0.01}}]}))
    changes = asyncio.Queue()

    def bot_request(request):
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "getMe":
            return ok({"id": 1000, "username": "test_bot"})
        if method == "getUpdates":
            return ok([])
        payload = json.loads(request.content)
        changes.put_nowait((method, payload))
        return ok({"message_id": 42} if method == "sendMessage" else True)

    async def next_change():
        return await asyncio.wait_for(changes.get(), timeout=3)

    async def check_timeout(request):
        assert request.url.path == "/v1/issues/board"
        assert request.extensions["timeout"]["read"] == 15.0
        assert request.extensions["timeout"]["connect"] == 3.0

    try:
        adapter = create_app(tmp_path, tmp_path / "tg", "http://core.test", telegram,
            source_transport=httpx.MockTransport(bot_request),
            core_http=httpx.AsyncClient(transport=httpx.ASGITransport(app=core),
                                        event_hooks={"request": [check_timeout]}))
        async with adapter.router.lifespan_context(adapter):
            method, payload = await next_change()
            assert method == "sendMessage" and "待处理 0" in payload["text"]
            assert (payload["chat_id"], payload["message_thread_id"]) == (CHAT, THREAD)
            assert (await next_change())[0] == "pinChatMessage"

            item = issues.create(IssueCreateArgs(title="模拟故障", description="私有复现详情"))
            method, payload = await next_change()
            assert method == "editMessageText" and payload["message_id"] == 42
            assert "#1 [L3·待处理] 模拟故障" in payload["text"] and "私有复现详情" not in payload["text"]
            issues.update(IssueUpdateArgs(issue_id=item.id, status="investigating"))
            method, payload = await next_change()
            assert method == "editMessageText" and "调查中 1" in payload["text"]
            issues.close(IssueCloseArgs(issue_id=item.id, resolution="测试修复"))
            method, payload = await next_change()
            assert method == "editMessageText" and "最近 7 天关闭 1 条" in payload["text"]
            assert payload["message_id"] == 42 and changes.empty()
    finally:
        await ctx.close_http()
        ctx.store.close()


async def test_pending_board_send_survives_restart_and_corrupt_state_is_identifiable(tmp_path):
    calls = []

    def send(request):
        calls.append(request.method)
        if len(calls) == 1:
            return error(429, "retry")
        raise httpx.ReadTimeout("unknown")

    bot = TelegramBotClient("1000:fixture", transport=httpx.MockTransport(send))
    store = AdapterStore(tmp_path)
    try:
        store.db.execute("CREATE TABLE tg_state(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        board = IssuesBoardSync(bot, store, channel_id="tg", chat_id=CHAT, thread_id=THREAD)
        with pytest.raises(TelegramError):
            await board.sync_once("新建")
        assert board._load() is None
        with pytest.raises(TelegramError):
            await board.sync_once("重试")
        store.close()
        store = AdapterStore(tmp_path)
        board = IssuesBoardSync(bot, store, channel_id="tg", chat_id=CHAT, thread_id=THREAD)
        with pytest.raises(TelegramError) as pending:
            await board.sync_once("有变化")
        assert pending.value.category == "PendingBoardSend"
        store.db.execute("UPDATE tg_state SET value='{\"wrong\":true}'")
        with pytest.raises(TelegramError) as corrupt:
            await board.sync_once("有变化")
        assert corrupt.value.category == "InvalidBoardState"
        assert len(calls) == 2
    finally:
        store.close()
        await bot.aclose()
