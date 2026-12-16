import asyncio
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import subprocess
import sys
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from hypo_agent.console.ops_events import ingest_ops_event
from hypo_agent.core import create_app
from hypo_agent.ops_notify import mail_watch
from hypo_agent.ops_notify.deliver import DeliveryResult, OpsNotifier
from hypo_agent.ops_notify.mail_store import MailStore, _utc_iso
from hypo_agent.schema import OpsEventRequest


START = datetime(2026, 12, 6, 8, tzinfo=timezone.utc)


@pytest.fixture
def watch(tmp_path):
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text("principles: 测试活规则\naccount_labels: {campus: 校内邮箱}\n", encoding="utf-8")
    archive = tmp_path / "archive.db"
    return dict(policy=mail_watch.load_policy(policy_path), archive_path=archive,
                state_path=tmp_path / "state.json", now=START, classify=Mock(return_value=0.88),
                summarize=Mock(return_value=dict(summary="教务处要求明天 18:00 前确认选课结果", deadline="明天 18:00",
                                                 amount="", action="登录教务系统确认选课", facts=["逾期不再补选"])),
                notifier=Mock(deliver=AsyncMock(return_value=DeliveryResult(True, True, alerted=True))))


def put(watch, fingerprint, offset, *, account="campus", subject="事项 <例>", snippet="测试正文", is_otp=False):
    stamp = (START + timedelta(seconds=offset)).isoformat()
    return MailStore(watch["archive_path"]).upsert(
        fingerprint=fingerprint, account_id=account, account_label="归档邮箱", date_iso=stamp,
        received_iso=stamp, subject=subject, sender="教务办公室", snippet=snippet,
        body_text=f"长正文 {snippet}", is_otp=is_otp)


def archive_rows(watch):
    store = MailStore(watch["archive_path"], read_only=True)
    return {row["mail_id"]: row for row in store.search(days=None, limit=2000)}


def state(watch):
    return json.loads(watch["state_path"].read_text())


def test_first_tick_skips_existing_history_and_future_dated_rows(watch):
    old = put(watch, "old", -1)
    future = put(watch, "future-dated", 30)
    before = watch["archive_path"].read_bytes()

    assert mail_watch.run_tick(**watch) == dict(ok=True, initialized=True, watermark=_utc_iso(START), results=[])
    assert watch["archive_path"].read_bytes() == before
    assert state(watch)["watermark"] == _utc_iso(START)
    assert "seen" not in state(watch)
    with sqlite3.connect(watch["state_path"].with_suffix(".json.sqlite3")) as db:
        assert {row[0] for row in db.execute("SELECT mail_id FROM seen")} == {old, future}
    put(watch, "old", 10, account="other-account")
    put(watch, "late-historical", -10)
    assert mail_watch.run_tick(**watch)["results"] == []
    watch["classify"].assert_not_called()
    watch["notifier"].deliver.assert_not_awaited()


def test_thresholds_backfill_and_fingerprint_dedup(watch):
    put(watch, "seed", -1)
    mail_watch.run_tick(**watch)
    urgent = put(watch, "urgent", 10)
    important = put(watch, "important", 11)
    silent = put(watch, "silent", 12)
    watch["classify"].side_effect = [0.88, 0.75, 0.749, 0.879]

    report = mail_watch.run_tick(**watch)
    assert [(item["mail_id"], item["tier"]) for item in report["results"]] == [
        (urgent, "L1"), (important, "L2"), (silent, "L3")]
    l1, l2 = [call.kwargs for call in watch["notifier"].deliver.await_args_list]
    # L1 keeps a silent Telegram record and still alerts the owner through Core.
    assert (l1["severity"], l1["topic"], l1["silent"]) == ("alert", "ops", True) and not l1.get("archive_only")
    assert l1["plain_text"].splitlines()[:2] == ["⚠️ 事项 <例>", "教务处要求明天 18:00 前确认选课结果"]
    for fact in ("来自：教务办公室", "时间：明天 18:00", "逾期不再补选", "建议：登录教务系统确认选课", "邮件 · 校内邮箱"):
        assert fact in l1["plain_text"]
    assert l1["notice"]["title"] == "事项 <例>" and l1["notice"]["action"] == "登录教务系统确认选课"
    assert "&lt;例&gt;" in l1["html_text"]
    assert (l2["severity"], l2["topic"]) == ("info", "ops") and not l2.get("archive_only")
    assert watch["summarize"].call_count == 2
    rows = archive_rows(watch)
    assert [(rows[mail_id]["is_important"], rows[mail_id]["severity"]) for mail_id in (urgent, important, silent)] == [
        (True, "alert"), (True, "info"), (False, None)]

    assert put(watch, "urgent", 15, account="other-account") == urgent
    late = put(watch, "late-archive", 10)
    report = mail_watch.run_tick(**watch)
    assert [(item["mail_id"], item["tier"]) for item in report["results"]] == [(late, "L2")]
    assert mail_watch.run_tick(**watch)["results"] == []
    assert watch["classify"].call_count == 4 and watch["notifier"].deliver.await_count == 3
    assert archive_rows(watch)[urgent]["severity"] == "alert"


def test_otp_only_passes_masked_hint_and_handles_already_redacted_mail(watch):
    put(watch, "seed", -1)
    mail_watch.run_tick(**watch)
    legacy = put(watch, "legacy-otp", 1, subject="验证码申请", snippet="验证码 A12B34。其他私密正文")
    redacted = put(watch, "redacted-otp", 2, subject="验证码 X34A56", snippet="验证码 X34A56", is_otp=True)

    report = mail_watch.run_tick(**watch)
    assert [item["tier"] for item in report["results"]] == ["OTP", "OTP"]
    watch["classify"].assert_not_called()
    fast, fallback = [call.kwargs for call in watch["notifier"].deliver.await_args_list]
    assert (fast["severity"], fast["topic"]) == ("notice", "ops")
    assert "A12B34" not in fast["html_text"]
    for card in (fast["html_text"], fast["plain_text"], fallback["plain_text"]):
        assert "教务办公室 验证码" in card and "收到于 12-06 16:00" in card and "邮件 · 校内邮箱" in card
    assert "A12B34" not in fast["plain_text"] and "A12B34" not in json.dumps(fast["notice"], ensure_ascii=False)
    assert "打开原邮件" in fallback["html_text"]
    assert "请查看邮件中的验证码。" not in fallback["plain_text"]
    for value in (str(report), watch["state_path"].read_text(), fallback["plain_text"], fallback["html_text"]):
        assert "A12B34" not in value and "X34A56" not in value and "私密正文" not in value
    assert archive_rows(watch)[legacy]["severity"] == archive_rows(watch)[redacted]["severity"] == "notice"
    assert mail_watch.run_tick(**watch)["results"] == []


def test_disabling_otp_passthrough_keeps_code_out_of_model_and_delivery(watch, tmp_path):
    policy_path = tmp_path / "no-otp.yaml"
    policy_path.write_text("principles: 测试规则\notp_passthrough: false\n", encoding="utf-8")
    watch["policy"] = mail_watch.load_policy(policy_path)
    put(watch, "seed", -1)
    mail_watch.run_tick(**watch)
    put(watch, "otp-disabled", 1, subject="验证码 R67B89", is_otp=True)

    assert mail_watch.run_tick(**watch)["results"][0]["tier"] == "L3"
    watch["classify"].assert_not_called()
    watch["notifier"].deliver.assert_not_awaited()


def test_dry_run_cli_reports_json_without_creating_or_updating_files(watch, tmp_path, monkeypatch, capsys):
    put(watch, "seed", -1)
    state_path = tmp_path / "new-state" / "state.json"
    original = mail_watch.run_tick
    monkeypatch.setattr(mail_watch, "run_tick", lambda **kwargs: original(**{
        **kwargs, "classify": watch["classify"], "now": START, "notifier": watch["notifier"]}))
    monkeypatch.setattr(sys, "argv", ["mail_watch", "--dry-run", "--state", str(state_path),
                                   "--archive", str(watch["archive_path"]), "--policy", str(tmp_path / "policy.yaml")])
    assert mail_watch.main() == 0
    assert json.loads(capsys.readouterr().out)["initialized"] is True
    assert not state_path.parent.exists()

    original(**{**watch, "state_path": state_path})
    mail_id = put(watch, "new", 1)
    before_db = watch["archive_path"].read_bytes()
    before_state = state_path.read_bytes()
    assert mail_watch.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["results"] == [dict(mail_id=mail_id, tier="L1", score=0.88, status="preview")]
    assert result["watermark"] == _utc_iso(START)
    assert state_path.read_bytes() == before_state and watch["archive_path"].read_bytes() == before_db
    watch["notifier"].deliver.assert_not_awaited()


@pytest.mark.parametrize("budget", ["time", "scores"])
def test_tick_budget_defers_backlog_without_skipping_otp(watch, monkeypatch, budget):
    put(watch, "seed", -1)
    mail_watch.run_tick(**watch)
    put(watch, "first", 1)
    later = put(watch, "later", 2)
    put(watch, "otp", 3, is_otp=True)
    with monkeypatch.context() as patch:
        if budget == "time":
            patch.setattr(mail_watch, "perf_counter", Mock(side_effect=[0, 1, mail_watch.TICK_WORK_SECONDS]))
        else:
            patch.setattr(mail_watch, "MAX_SCORES_PER_TICK", 1)
        result = mail_watch.run_tick(**watch)
    assert result["ok"]
    assert [item["status"] for item in result["results"]] == ["processed", "deferred", "processed"]
    assert state(watch)["pending"] == {later: None}
    assert [item["mail_id"] for item in mail_watch.run_tick(**watch)["results"]] == [later]
    assert watch["classify"].call_count == 2


def test_model_timeout_retries_and_allows_otp_to_pass(watch, caplog):
    put(watch, "seed", -1)
    mail_watch.run_tick(**watch)
    missing = put(watch, "model-timeout", 1)
    next_mail = put(watch, "next-mail", 2)
    otp_mail = put(watch, "otp", 3, subject="验证码", is_otp=True)
    watch["classify"].side_effect = httpx.ReadTimeout("should not log private response")

    result = mail_watch.run_tick(**watch)
    assert not result["ok"] and result["watermark"] == _utc_iso(START)
    assert [item["status"] for item in result["results"]] == ["classification_failed", "deferred", "processed"]
    assert "should not log private response" not in caplog.text
    assert archive_rows(watch)[missing]["severity"] is None
    assert state(watch)["pending"] == {missing: None, next_mail: None}
    assert archive_rows(watch)[otp_mail]["severity"] == "notice"
    assert watch["classify"].call_count == 1 and watch["notifier"].deliver.await_count == 1

    # Sync can update the receive time of a fingerprint. The failed ID remains eligible.
    put(watch, "model-timeout", -2, account="other-account")
    watch["classify"].side_effect = None
    assert mail_watch.run_tick(**watch)["ok"]
    assert not state(watch)["pending"]
    assert mail_watch.run_tick(**watch)["results"] == []
    assert watch["classify"].call_count == 3 and watch["notifier"].deliver.await_count == 3


def test_delivery_failure_retries_the_same_payload_without_rescoring(watch):
    put(watch, "seed", -1)
    mail_watch.run_tick(**watch)
    mail_id = put(watch, "retry-send", 1)
    watch["notifier"].deliver.side_effect = [
        DeliveryResult(False, True, alerted=False, tg_required=False),
        DeliveryResult(False, True, alerted=True, tg_required=False),
    ]

    assert not mail_watch.run_tick(**watch)["ok"]
    assert state(watch)["watermark"] == _utc_iso(START)
    assert state(watch)["pending"][mail_id]["tier"] == "L1"
    put(watch, "retry-send", 1, subject="同步改变了邮件头")
    assert mail_watch.run_tick(**watch)["ok"]
    first, second = watch["notifier"].deliver.await_args_list
    assert first == second
    watch["classify"].assert_called_once()
    assert state(watch)["pending"] == {}


def test_readonly_archive_retains_decision_without_delivering(watch, monkeypatch):
    put(watch, "seed", -1)
    mail_watch.run_tick(**watch)
    mail_id = put(watch, "readonly", 1)
    original = mail_watch._connect
    monkeypatch.setattr(mail_watch, "_connect", lambda path, **kwargs: original(path))

    result = mail_watch.run_tick(**watch)
    assert not result["ok"] and result["results"][0]["status"] == "archive_failed"
    assert archive_rows(watch)[mail_id]["severity"] is None
    assert state(watch)["watermark"] == _utc_iso(START)
    watch["notifier"].deliver.assert_not_awaited()

    monkeypatch.undo()
    assert mail_watch.run_tick(**watch)["ok"]
    watch["classify"].assert_called_once()


def test_decisions_wire_uses_live_policy_and_validated_score(watch, monkeypatch):
    put(watch, "seed", -1)
    mail_watch.run_tick(**watch)
    monkeypatch.setenv("HYPO_MAIL_DECISIONS_MODEL", "fixture-model")
    put(watch, "judge", 1, snippet="给模型的邮件摘要")
    monkeypatch.setattr(mail_watch, "decisions_client", lambda: httpx.Client(transport=httpx.MockTransport(handle)))
    watch["classify"] = None

    def handle(request):
        assert request.url == mail_watch.DECISIONS_URL
        payload = json.loads(request.content)
        assert payload["model"] == "fixture-model"
        inputs = json.loads(payload["input"])
        assert inputs["policy_principles"].strip() == "测试活规则" and inputs["snippet"] == "给模型的邮件摘要"
        assert inputs["body"] == "长正文 给模型的邮件摘要" and inputs["body_chars"] == len("长正文 给模型的邮件摘要")
        assert (inputs["important_threshold"], inputs["urgent_threshold"]) == (0.75, 0.88)
        assert [question["name"] for question in payload["questions"]] == ["score"]
        return httpx.Response(200, json={"model": "fake", "answers": [{"name": "score", "type": "noul", "noul": .88}]})

    assert mail_watch.run_tick(**watch)["results"][0]["tier"] == "L1"
    assert "教务处要求明天 18:00 前确认选课结果" in watch["notifier"].deliver.await_args.kwargs["plain_text"]


def test_mail_import_does_not_initialize_judge_background():
    subprocess.run([sys.executable, "-c", (
        "import sys; import hypo_agent.ops_notify.mail_watch; "
        "assert 'hypo_agent.judge.background' not in sys.modules"
    )], check=True)


def test_chat_route_classifies_with_the_same_watermark_and_thresholds(watch, monkeypatch):
    put(watch, "seed", -1)
    mail_watch.run_tick(**watch)
    put(watch, "chat-route", 1)
    monkeypatch.setenv(mail_watch.CHAT_BASE_ENV, "http://127.0.0.1:9999/v1")
    monkeypatch.setenv("HYPO_OPS_LLM_MODEL", "fixture")
    monkeypatch.delenv("HYPO_OPS_LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    watch["classify"] = None
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={
        "choices": [{"message": {"content": '{"score": 0.75}'}}],
    })))
    monkeypatch.setattr(mail_watch.httpx, "Client", lambda **kwargs: client)

    result = mail_watch.run_tick(**watch, dry_run=True)
    assert result["ok"] and result["results"][0]["tier"] == "L2"
    assert result["watermark"] == _utc_iso(START)
    assert state(watch)["watermark"] == _utc_iso(START)
    watch["notifier"].deliver.assert_not_awaited()


def test_delivery_uses_real_core_wechat_route_and_silent_telegram(watch, tmp_path, demo_config, adapter_mock):
    put(watch, "seed", -1)
    mail_watch.run_tick(**watch)
    put(watch, "urgent", 1)
    put(watch, "info", 2)
    watch["classify"].side_effect = [0.88, 0.75]
    ctx = create_app(demo_config, tmp_path / "core").state.ctx
    asyncio.run(ctx.http.aclose())
    ctx.http = adapter_mock.client()
    telegram = []

    async def deliver_http(request):
        data = json.loads(request.content)
        if request.url.path == "/v1/console/ops-events":
            result = await ingest_ops_event(ctx, OpsEventRequest.model_validate(data))
            return httpx.Response(200, json=result.model_dump())
        assert request.url.path == "/v1/notify"
        telegram.append(data)
        return httpx.Response(200, json={"channel_message_id": "fake-tg-id"})

    watch["notifier"] = OpsNotifier(config_dir=demo_config, ledger_path=tmp_path / "deliveries.db",
        env={"HYPO_CONSOLE_TOKEN": "fake", "HYPO_TELEGRAM_ADAPTER_URL": "http://fake-tg",
             "HYPO_TELEGRAM_ADAPTER_TOKEN": "fake"}, transport=httpx.MockTransport(deliver_http))
    try:
        assert mail_watch.run_tick(**watch)["ok"]
        assert mail_watch.run_tick(**watch)["results"] == []
        assert [(tg["topic"], tg["silent"]) for tg in telegram] == [("ops", True), ("ops", True)]
        wx, = adapter_mock.sent.values()
        text = wx[0].content[0].text
        assert text.splitlines()[0] == "事项 <例>：教务处要求明天 18:00 前确认选课结果。"
        for fact in ("来自：教务办公室", "时间：明天 18:00", "逾期不再补选", "建议：登录教务系统确认选课。"):
            assert fact in text
        assert any("/sim_wechat/v1/send" == request.url.path for request in adapter_mock.requests)
    finally:
        asyncio.run(ctx.close_http())
        ctx.store.close()


def test_score_mail_uses_gemini_decisions_when_gemini_key_present(watch, monkeypatch):
    monkeypatch.delenv("HYPO_MAIL_DECISIONS_MODEL", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    seen = {}

    def handle(request):
        seen["url"] = str(request.url)
        seen["key"] = request.headers.get("x-goog-api-key")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "answers": {"score": {"type": "noul", "noul": 0.91, "confidence": 0.91}},
            "usage": {"total_input_tokens": 120},
        })

    client = httpx.Client(transport=httpx.MockTransport(handle),
                          headers={"x-goog-api-key": "fake-gemini-key", "Content-Type": "application/json"})
    mail = {"sender": "教务处", "subject": "选课截止提醒", "date_iso": "2026-12-07T10:00:00+08:00", "snippet": "今晚截止"}
    score = mail_watch.score_mail(client, watch["policy"], "校内邮箱", mail)
    assert seen["url"] == mail_watch.GEMINI_DECISIONS_URL
    assert seen["key"] == "fake-gemini-key"
    assert seen["body"]["model"] == f"models/{mail_watch.GEMINI_DECISIONS_MODEL}"
    policy_file = watch["state_path"].parent / "policy.yaml"
    policy_file.write_text("principles: test\ndecisions_model: models/custom")
    mail_watch.score_mail(client, mail_watch.load_policy(policy_file), "测试", mail)
    assert seen["body"]["model"] == "models/custom"
    assert set(seen["body"]["questions"]) == {"score"}
    assert seen["body"]["questions"]["score"]["type"] == "noul"
    assert score == pytest.approx(0.91)


async def test_archive_receipt_does_not_finalize_unconfirmed_owner_alert(tmp_path):
    attempts = []
    def handler(request):
        attempts.append(request.url.path)
        return httpx.Response(200, json={"evt_id": "evt_test", "bat_id": "bat_test",
                                          "duplicate": len(attempts) > 1, "alerted": len(attempts) > 1})
    notifier = OpsNotifier(config_dir=tmp_path, ledger_path=tmp_path / "ledger.db",
                           env={"HYPO_CONSOLE_TOKEN": "fixture"}, transport=httpx.MockTransport(handler))
    args = dict(severity="alert", topic="ops", dedup_key="unit:review", plain_text="提醒", html_text="提醒",
                archive_only=True)
    first = await notifier.deliver(**args)
    assert first.core_ok and not first.tg_ok and not first.alerted
    second = await notifier.deliver(**args)
    assert second.core_ok and second.alerted and not second.tg_ok
    assert await notifier.deliver(**args) == second
    assert attempts == ["/v1/console/ops-events"] * 2


def test_sender_display_and_full_subject_without_field_clipping():
    raw = '"Student SIST" <student.sist@example.edu.cn>'
    assert mail_watch.sender_display(raw) == "Student SIST（example.edu.cn）"
    assert mail_watch.sender_display("教务办公室") == "教务办公室"
    assert mail_watch.service_name({"sender": "noreply <noreply@accounts.example.co.uk>"}) == "example.co.uk"
    subject = "关于 2026 春季学期研究生选课时间安排、学分费缴纳与逾期补选规则调整的正式通知（请所有研究生务必阅读）"
    mail = {"sender": raw, "subject": subject, "snippet": "", "received_iso": "2026-12-08T02:00:00+00:00",
            "date_iso": "2026-12-08T10:00:00+08:00", "body_text": ""}
    notice = mail_watch._mail_notice(mail, "校内邮箱", dict(summary="选课 12 月 15 日截止", deadline="", amount="",
                                                          action="", facts=[]))
    assert notice.title == subject and notice.who == "Student SIST（example.edu.cn）"


def test_fallback_summary_reads_body_for_deadline_amount_and_action(monkeypatch):
    monkeypatch.delenv(mail_watch.CHAT_BASE_ENV, raising=False)
    body = ("各位同学好，\n\n2026年春季学期选课将于12月15日 18:00截止。请登录教务系统完成选课，逾期不再补选。\n\n"
            "学分费按 120元/学分 收取。\n\n-----Original Message-----\nFrom: 旧邮件里的 99999元")
    mail = {"sender": "教务处 <jwc@example.edu.cn>", "subject": "选课通知", "snippet": "各位同学好，",
            "body_text": body, "date_iso": "2026-12-08T10:00:00+08:00", "received_iso": "2026-12-08T02:00:00+00:00"}
    facts = mail_watch.summarize_mail("校内邮箱", mail)
    assert "12月15日 18:00截止" in facts["summary"]
    assert facts["deadline"] == "12月15日 18:00" and facts["amount"] == "120元"
    assert "登录教务系统完成选课" in facts["action"]
    assert "99999" not in json.dumps(facts, ensure_ascii=False)


def test_summary_model_failure_falls_back_to_body_not_boilerplate(monkeypatch):
    monkeypatch.setenv(mail_watch.CHAT_BASE_ENV, "http://127.0.0.1:9999/v1")
    monkeypatch.setenv("HYPO_OPS_LLM_MODEL", "fixture")
    monkeypatch.delenv("HYPO_OPS_LLM_API_KEY", raising=False)
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(503)))
    mail = {"sender": "财务处 <cw@example.edu.cn>", "subject": "报销到账", "snippet": "",
            "body_text": "您 12 月 3 日提交的报销 ¥1,280.50 已到账。", "date_iso": "x", "received_iso": "x"}
    facts = mail_watch.summarize_mail("校内邮箱", mail, client=client)
    assert facts["amount"] == "¥1,280.50" and "已到账" in facts["summary"]


def test_summary_model_output_is_used_and_body_is_budgeted(monkeypatch):
    monkeypatch.setenv(mail_watch.CHAT_BASE_ENV, "http://127.0.0.1:9999/v1")
    monkeypatch.setenv("HYPO_OPS_LLM_MODEL", "fixture")
    monkeypatch.delenv("HYPO_OPS_LLM_API_KEY", raising=False)
    seen = {}

    def handle(request):
        seen["data"] = json.loads(json.loads(request.content)["messages"][1]["content"])
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({
            "summary": "导师约你周五下午讨论开题", "deadline": "周五 14:00", "amount": "",
            "action": "回复导师确认能否参加", "facts": ["地点：信息楼 1A-301"]}, ensure_ascii=False)}}]})

    filler = "\n\n".join(f"背景段落 {index} " + "很长的说明" * 40 for index in range(120))
    mail = {"sender": "王老师 <wang@example.edu.cn>", "subject": "开题", "snippet": "",
            "body_text": "王同学：\n\n" + filler + "\n\n请在周四前回复能否周五 14:00 来讨论。",
            "date_iso": "x", "received_iso": "x"}
    facts = mail_watch.summarize_mail("校内邮箱", mail,
                                      client=httpx.Client(transport=httpx.MockTransport(handle)))
    assert facts["action"] == "回复导师确认能否参加" and facts["facts"] == ["地点：信息楼 1A-301"]
    assert len(seen["data"]["body"]) <= mail_watch.SUMMARY_BODY_BUDGET < seen["data"]["body_chars"]
    assert "请在周四前回复能否周五 14:00 来讨论。" in seen["data"]["body"]


def test_otp_real_delivery_ledger_and_wire_are_redacted(watch, tmp_path):
    put(watch, "seed", -1)
    mail_watch.run_tick(**watch)
    put(watch, "legacy", 1, subject="验证码 A12B34", snippet="验证码 A12B34")
    ledger = tmp_path / "deliveries.db"
    requests = []

    def handle(request):
        requests.append(request.content.decode())
        if request.url.path == "/v1/notify":
            return httpx.Response(200, json={"channel_message_id": "fake"})
        return httpx.Response(200, json={"evt_id": "evt_test",
                                         "bat_id": "bat_test", "duplicate": False, "alerted": False})

    watch["notifier"] = OpsNotifier(config_dir=tmp_path, ledger_path=ledger,
        env={"HYPO_CONSOLE_TOKEN": "fake", "HYPO_TELEGRAM_ADAPTER_URL": "http://fake-tg",
             "HYPO_TELEGRAM_ADAPTER_TOKEN": "fake"}, transport=httpx.MockTransport(handle))
    assert mail_watch.run_tick(**watch)["ok"]
    with sqlite3.connect(ledger) as db:
        payload = db.execute("SELECT payload FROM deliveries").fetchone()[0]
    assert "A12B34" not in payload + str(requests)
    for field in ("plain_text", "html_text"):
        assert "打开原邮件" in json.loads(payload)[field]


def test_pdf_order_uses_archive_flag_and_only_attachment_names(watch):
    put(watch, "seed", -1)
    mail_watch.run_tick(**watch)
    mid = put(watch, "order", 1, snippet="订单号 123456，请勿告知他人验证码")
    with sqlite3.connect(watch["archive_path"]) as db:
        db.execute("CREATE TABLE mail_attachments(mail_id, part_index, filename, cached_path, data BLOB)")
        db.execute("INSERT INTO mail_attachments VALUES(?,1,'订单.pdf','private',x'00')", (mid,))
    assert mail_watch.run_tick(**watch)["results"][0]["tier"] == "L1"
    inputs = mail_watch._mail_inputs("校邮", watch["classify"].call_args.args[-1], 4000)
    assert inputs["attachment_count"] == 1 and inputs["attachment_names"] == ["订单.pdf"]
    assert "private" not in json.dumps(inputs)


def test_offline_legacy_otp_is_hidden_before_matching(watch):
    mid = put(watch, "old", 1, subject="验证码 A12B34", snippet="A12B34")
    with sqlite3.connect(watch["archive_path"]) as db:
        db.execute("UPDATE mails SET is_otp=1")
    store = MailStore(watch["archive_path"], read_only=True)
    assert not store.search("A12B34", days=None)
    assert "A12B34" not in str(store.search(days=None)) + str(store.read(mid))


def test_seen_migration_preserves_old_ids_and_late_arrivals(watch):
    old = put(watch, "existing", 15)
    new = put(watch, "late", 10)
    watch["state_path"].write_text(json.dumps(dict(version=1, seen=[old], pending={}, start_after=_utc_iso(START),
                                                    watermark=_utc_iso(START + timedelta(seconds=20)))))
    assert mail_watch.run_tick(**watch, dry_run=True)["results"][0]["mail_id"] == new
    assert not watch["state_path"].with_suffix(".json.sqlite3").exists()
    assert [item["mail_id"] for item in mail_watch.run_tick(**watch)["results"]] == [new]
    assert state(watch)["version"] == 2 and "seen" not in state(watch)
    assert not mail_watch.run_tick(**watch)["results"]


def test_mail_archive_without_telegram_completes_once(watch, tmp_path):
    put(watch, "seed", -1)
    mail_watch.run_tick(**watch)
    put(watch, "important", 1)
    watch["classify"].return_value = 0.8
    calls = []

    def archive(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"evt_id": "evt_test", "bat_id": "bat_test",
                                         "duplicate": False, "alerted": False})

    watch["notifier"] = OpsNotifier(config_dir=tmp_path, ledger_path=tmp_path / "ledger.db",
        env={"HYPO_CONSOLE_TOKEN": "fixture"}, transport=httpx.MockTransport(archive))
    assert mail_watch.run_tick(**watch)["ok"]
    assert mail_watch.run_tick(**watch)["results"] == []
    assert calls == ["/v1/console/ops-events"] and not state(watch)["pending"]


def test_decisions_no_implicit_proxy(monkeypatch):
    for name in ("HTTPS_PROXY", "TELEGRAM_PROXY_URL", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    factory = Mock()
    monkeypatch.setattr(mail_watch.httpx, "Client", factory)
    mail_watch.decisions_client()
    assert factory.call_args.kwargs["proxy"] is None


def test_enabled_telegram_retries_even_after_owner_confirmation(watch):
    put(watch, "seed", -1)
    mail_watch.run_tick(**watch)
    put(watch, "urgent", 1)
    watch["notifier"].deliver.side_effect = [
        DeliveryResult(False, True, alerted=True), DeliveryResult(True, True, alerted=True),
    ]
    assert not mail_watch.run_tick(**watch)["ok"]
    assert mail_watch.run_tick(**watch)["ok"]
    watch["classify"].assert_called_once()
