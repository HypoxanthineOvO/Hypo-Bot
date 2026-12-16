from datetime import datetime, timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hypo_agent.console.ops_events import ingest_ops_event
from hypo_agent.ops_notify import DeliveryResult, OpsNotifier, agenda_watch, coding_watch
from hypo_agent.proactive.pulse import coding_session_activity

AT = datetime(2026, 12, 8, 9, 0, tzinfo=agenda_watch.TZ)


@pytest.mark.parametrize("tg_first", [False, True])
def test_agenda_replays_original_version_and_sends_changed_location(tmp_path, tg_first):
    notifier = OpsNotifier(ledger_path=tmp_path / "ledger.db", config_dir=tmp_path, env={})
    (tmp_path / "channels.yaml").write_text("channels: [{id: tg, enabled: true}]")
    archived = SimpleNamespace(alerted=False)
    notifier._post_core = AsyncMock(side_effect=[None, archived, archived] if tg_first else [archived, archived])
    notifier._post_telegram = AsyncMock(side_effect=["1", "2"] if tg_first else [None, "1", "2"])
    event = dict(id="e", date="2026-12-08", time="09:30", title="组会", location="北楼")

    def tick(minutes):
        return agenda_watch.run_tick(now=AT + timedelta(minutes=minutes), notifier=notifier,
                                     fetch=lambda: {"events": [event]})

    assert not tick(0)
    assert tick(1)
    first = notifier._post_core.await_args.args[1]
    first_tg = notifier._post_telegram.await_args.args[2]
    assert "09:00" in first.text and "09:00" in first_tg.text
    assert "09:01" not in first.text and "09:01" not in first_tg.text
    assert notifier._post_core.await_count + notifier._post_telegram.await_count == 3
    event["location"] = "南楼"
    assert tick(2)
    changed = notifier._post_core.await_args.args[1]
    assert "南楼" in changed.text and changed.dedup_key != first.dedup_key
    assert notifier._post_telegram.await_args.args[2].snd_id != first_tg.snd_id


def test_daily_version_ignores_clock_but_tracks_titles_and_times():
    event = dict(id="e", date="2026-12-08", time="14:00", title="组会", location="北楼")
    notifier = Mock(deliver=AsyncMock(return_value=DeliveryResult(True, True)))

    def key(minute):
        assert agenda_watch.run_tick(now=AT + timedelta(minutes=minute), force_daily=True, notifier=notifier,
                                     fetch=lambda: {"events": [event]})
        return notifier.deliver.await_args.kwargs["dedup_key"]

    original = key(0)
    assert key(1) == original
    event["title"] = "答辩"
    changed = key(2)
    event["time"] = "15:00"
    assert len({original, changed, key(3)}) == 3


def coding_event(**changes):
    record = dict(provider="codex", session_id="session", completion_id="turn", thread_source="user",
                  cwd="/tmp/Project", completed_at=AT.timestamp(), event_type="question",
                  session_title="会话 · 标题", question="该如何改", final_text="请确认")
    return {**record, **changes}


@pytest.mark.parametrize("cwd", ["/tmp/real-project", "/var/tmp/real-project"])
def test_user_tmp_thread_is_not_automation(cwd):
    assert not coding_watch.is_subagent_record(coding_event(cwd=cwd, source="exec"))
    assert not coding_watch.is_subagent_record(coding_event(cwd=cwd, thread_source=None))
    assert coding_watch.is_subagent_record(coding_event(cwd=cwd, thread_source="subagent"))


def test_coding_only_records_real_notifications_and_does_not_requeue_expired(tmp_path):
    record = coding_event()
    snapshot = dict(sources=[{"provider": "codex"}], completions=[record])
    fleet = Mock()
    fleet.collect_all.return_value = {"host": SimpleNamespace(ok=True, snapshot=snapshot)}
    notifier = Mock(deliver=AsyncMock(side_effect=[
        DeliveryResult(False, True), DeliveryResult(False, True), DeliveryResult(True, False, "1"),
        DeliveryResult(True, True, "1"), DeliveryResult(True, True, "1"),
    ]))
    path = tmp_path / "state.json"

    def tick(at):
        return coding_watch.run_tick(now=at, state_path=path, legacy_path=tmp_path / "none",
                                     fleet=fleet, notifier=notifier)

    assert tick(AT)
    assert not json.loads(path.read_text())["notified"]
    record.update(completed_at=AT.timestamp() + 1, thread_source="subagent")
    assert tick(AT + timedelta(seconds=2))
    assert not json.loads(path.read_text())["notified"]
    record.update(thread_source="user")
    assert not tick(AT + timedelta(seconds=3))
    assert tick(AT + timedelta(hours=7))
    assert notifier.deliver.await_args.kwargs["archive_only"]
    assert not json.loads(path.read_text())["notified"]
    assert tick(AT + timedelta(hours=8))
    assert notifier.deliver.await_count == 2
    record.update(final_text="第一版")
    assert not tick(AT + timedelta(hours=9))
    state = json.loads(path.read_text())
    assert len(state["notified"]) == 1
    pending, = state["pending"].values()
    assert "core_ok" not in pending and "tg_ok" not in pending
    assert tick(AT + timedelta(hours=10))
    record.update(final_text="第二版")
    assert tick(AT + timedelta(hours=11))
    last = notifier.deliver.await_args.kwargs
    assert last["edit_message_id"] == "1" and last["dedup_key"] != pending["message"]["dedup_key"]


async def test_coding_archive_preserves_fields_and_occurrence_without_card_parsing(ctx, tmp_path, monkeypatch):
    monkeypatch.setattr(ctx, "now", lambda: AT + timedelta(minutes=15))
    notifier = OpsNotifier(ledger_path=tmp_path / "ledger.db", config_dir=tmp_path, env={})

    async def archive(http, request):
        return await ingest_ops_event(ctx, request)

    notifier._post_core = archive
    queued = coding_watch.queue_card({"active_cards": {}}, "session", "host", [coding_event()], AT.timestamp())
    message = queued["message"]
    message["plain_text"] = "✅ 卡片排版已变化"
    assert (await notifier.deliver(**message)).core_ok
    latest, sessions = coding_session_activity(ctx.store.path / "core.db", AT - timedelta(hours=1),
                                                AT + timedelta(hours=1))
    assert latest == AT
    assert sessions["session"] == dict(provider="codex", project="Project", title="会话 · 标题",
                                       status="waiting", last_at=AT)


async def test_offline_adapter_uses_topic_and_retries_html_as_text(tmp_path, monkeypatch):
    import httpx
    from hypo_agent.schema import TelegramNotifyRequest

    calls = []

    async def send(request):
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            return httpx.Response(400, json={"ok": False, "description": "can't parse entities"})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 19}})

    topics = tmp_path / "topics.json"
    topics.write_text(json.dumps({"chat_id": 1, "topics": {"ops": {"thread_id": 5, "name": "通知"}}}))
    monkeypatch.setattr("hypo_agent.ops_notify.deliver._env_file",
                        lambda _: {"TELEGRAM_OWNER_CHAT_ID": "1", "TELEGRAM_BOT_TOKEN": "0:fixture"})
    notifier = OpsNotifier(ledger_path=tmp_path / "ledger.db", config_dir=tmp_path,
                           env={"HYPO_TELEGRAM_TOPICS_FILE": str(topics)}, bot_transport=httpx.MockTransport(send))
    message = TelegramNotifyRequest(snd_id="test", topic="ops", text="<b>通知</b>", silent=True)
    assert await notifier._direct_telegram("test", message, None) == "19"
    assert calls[0]["parse_mode"] == "HTML"
    assert calls[1] == {"text": "通知", "chat_id": 1, "message_thread_id": 5, "disable_notification": True}


@pytest.mark.parametrize("ambiguous", [False, True])
async def test_partial_direct_delivery_keeps_first_id_and_resumes_only_after_rejection(tmp_path, monkeypatch, ambiguous):
    import httpx

    calls = []

    def bot(request):
        calls.append(json.loads(request.content))
        if len(calls) == 2:
            if ambiguous:
                raise httpx.ReadTimeout("unknown")
            return httpx.Response(429, json={"ok": False})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(calls)}})

    monkeypatch.setattr("hypo_agent.ops_notify.deliver._env_file",
                        lambda _: {"TELEGRAM_OWNER_CHAT_ID": "1", "TELEGRAM_BOT_TOKEN": "0:fixture"})
    (tmp_path / "topics.json").write_text(json.dumps({"chat_id": 1, "topics": {}}))
    settings = dict(config_dir=tmp_path, ledger_path=tmp_path / "ledger.db", bot_transport=httpx.MockTransport(bot),
                    env={"HYPO_TELEGRAM_ENV_FILE": "fixture", "HYPO_TELEGRAM_TOPICS_FILE": str(tmp_path / "topics.json")})
    message = dict(severity="notice", topic="5", dedup_key="parts", plain_text="原文",
                   html_text="字" * 4000 + '<a href="https://example.org">详情</a>', reply_markup={"inline_keyboard": []})
    notifier = OpsNotifier(**settings)
    notifier._post_core = AsyncMock(return_value=SimpleNamespace(alerted=False))
    assert not (await notifier.deliver(**message)).tg_ok
    # The adapter has returned. Do not start a new delivery through it.
    settings["env"].update(HYPO_TELEGRAM_ADAPTER_URL="http://adapter", HYPO_TELEGRAM_ADAPTER_TOKEN="fixture")
    settings["transport"] = httpx.MockTransport(lambda _: pytest.fail("unexpected adapter call"))
    result = await OpsNotifier(**settings).deliver(**message)
    assert calls[1]["text"] == "详情（https://example.org）"
    assert "reply_markup" in calls[0] and "reply_markup" not in calls[1]
    if ambiguous:
        assert not result.tg_ok and len(calls) == 2
    else:
        assert result.tg_ok and result.tg_message_id == "1"
        assert len(calls) == 3 and calls[1] == calls[2]


@pytest.mark.parametrize("channels", ["[]", """[{id: tg, enabled: false, endpoint: "http://adapter",
    token: fixture, seen_from: assistant, self_account: fixture}]"""])
async def test_profile_archives_without_telegram_receipt(tmp_path, monkeypatch, channels):
    import httpx
    import sqlite3

    monkeypatch.setenv("TEST_CORE_PORT", "18555")
    (tmp_path / "hypo-bot.yaml").write_text(
        'runtime: {host: localhost, port: "${TEST_CORE_PORT}", console_token: fixture}\n'
        f'channels:\n  channels: {channels}\n')
    calls = []

    def archive(request):
        calls.append(str(request.url))
        assert request.headers["authorization"] == "Bearer fixture"
        return httpx.Response(200, json={"evt_id": "evt_test", "bat_id": "bat_test",
                                         "duplicate": False, "alerted": False})

    notifier = OpsNotifier(config_dir=tmp_path, ledger_path=tmp_path / "ledger.db", env={},
                           transport=httpx.MockTransport(archive))
    message = dict(severity="info", topic="ops", dedup_key="archive", plain_text="归档", html_text="归档")
    result = await notifier.deliver(**message)
    assert result.complete("info") and not result.tg_ok and not result.tg_required
    assert await notifier.deliver(**message) == result
    assert calls == ["http://localhost:18555/v1/console/ops-events"]
    with sqlite3.connect(notifier.ledger_path) as db:
        assert db.execute("SELECT tg_ok,core_ok FROM deliveries").fetchone() == (0, 1)


def test_coding_archive_only_does_not_requeue_or_claim_telegram(tmp_path):
    record = coding_event()
    fleet = Mock()
    fleet.collect_all.return_value = {"host": SimpleNamespace(
        ok=True, snapshot=dict(sources=[{"provider": "codex"}], completions=[record]))}
    notifier = OpsNotifier(config_dir=tmp_path, ledger_path=tmp_path / "ledger.db", env={})
    notifier._post_core = AsyncMock(return_value=SimpleNamespace(alerted=False))
    notifier._post_telegram = AsyncMock()
    path = tmp_path / "state.json"

    def tick(seconds):
        return coding_watch.run_tick(now=AT + timedelta(seconds=seconds), state_path=path,
                                     legacy_path=tmp_path / "none", fleet=fleet, notifier=notifier)

    assert tick(0)
    record["completed_at"] += 1
    assert tick(2) and tick(3)
    state = json.loads(path.read_text())
    assert not state["notified"] and not state["active_cards"] and not state["pending"]
    notifier._post_core.assert_awaited_once()
    notifier._post_telegram.assert_not_awaited()


async def test_profile_enabled_telegram_retries_without_rearchiving(tmp_path):
    import httpx

    (tmp_path / "hypo-agent.yaml").write_text("""
runtime: {console_token: fixture}
channels:
  channels:
    - {id: tg, endpoint: "http://adapter", token: fixture, seen_from: assistant, self_account: fixture}
""")
    paths = []

    def handler(request):
        paths.append(request.url.path)
        if request.url.path == "/v1/console/ops-events":
            return httpx.Response(200, json={"evt_id": "evt_test", "bat_id": "bat_test",
                                             "duplicate": False, "alerted": False})
        assert str(request.url) == "http://adapter/v1/notify"
        if paths.count("/v1/notify") == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"channel_message_id": "1"})

    notifier = OpsNotifier(config_dir=tmp_path, ledger_path=tmp_path / "ledger.db", env={},
                           transport=httpx.MockTransport(handler))
    message = dict(severity="info", topic="ops", dedup_key="retry", plain_text="归档", html_text="归档")
    first = await notifier.deliver(**message)
    assert first.core_ok and first.tg_required and not first.complete("info")
    assert (await notifier.deliver(**message)).complete("info")
    assert paths.count("/v1/console/ops-events") == 1 and paths.count("/v1/notify") == 2


@pytest.fixture(autouse=True)
def isolated_telegram_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))


@pytest.mark.parametrize("contents,disabled,required", [
    ("export TELEGRAM_BOT_TOKEN='fixture'", False, True),
    ("TELEGRAM_BOT_TOKEN=fixture", True, False),
    ("TELEGRAM_BOT_TOKEN=' '", False, False),
    (None, False, False),
])
async def test_default_telegram_env(tmp_path, caplog, contents, disabled, required):
    path = tmp_path / ".config/hypo-agent/telegram.env"
    if contents is not None:
        path.parent.mkdir(parents=True)
        path.write_text(contents)
    if disabled:
        (tmp_path / "channels.yaml").write_text("channels: [{id: tg, enabled: false}]")
    notifier = OpsNotifier(config_dir=tmp_path, ledger_path=tmp_path / "ledger.db", env={})
    notifier._post_core = AsyncMock(return_value=SimpleNamespace(alerted=False))
    notifier._post_telegram = AsyncMock(return_value="1")
    with caplog.at_level("INFO"):
        result = await notifier.deliver(severity="info", topic="ops", dedup_key="default",
                                        plain_text="通知", html_text="通知")
    assert result.complete("info") and result.tg_required is required and result.tg_ok is required
    assert notifier._post_telegram.await_count == int(required)
    if not required and not disabled:
        assert "未配置 Telegram" in caplog.text
