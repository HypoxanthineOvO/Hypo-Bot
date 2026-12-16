"""Owner-facing notices keep every decision fact; only channel transports split long text."""
from datetime import datetime, timezone

from hypo_agent.console.ops_events import ingest_ops_event, owner_text
from hypo_agent.ops_notify import agenda_watch, cards, coding_watch
from hypo_agent.ops_notify.decision_notice import (
    DecisionNotice, notice_message, render_telegram, render_voice, render_wechat,
)
from hypo_agent.schema import OpsEventRequest

AT = datetime(2026, 12, 8, 9, 30, tzinfo=timezone.utc)
LONG_TITLE = "关于 2026 春季学期研究生选课时间安排、学分费缴纳与逾期补选规则调整的正式通知（请所有研究生务必阅读）"
NOTICE = DecisionNotice(
    title=LONG_TITLE, summary="选课 12 月 15 日 18:00 截止，逾期不再补选。", who="教务处（example.edu.cn）",
    when_or_deadline="12月15日 18:00", amount_or_metric="120元/学分", impact="影响下学期全部课程",
    action="登录教务系统完成选课并缴费", facts=["学分费随选课结果自动生成账单", "补选窗口取消"],
    source="邮件 · 校内邮箱", link="https://example.edu.cn/notice/1")


def test_telegram_render_keeps_all_fields_and_escapes():
    html, plain = render_telegram(NOTICE.model_copy(update={"title": LONG_TITLE + " <A&B>"}), at=AT, alert=True)
    assert plain.splitlines()[0] == "⚠️ " + LONG_TITLE + " <A&B>"
    for fact in ("来自：教务处（example.edu.cn）", "时间：12月15日 18:00", "数额：120元/学分", "影响：影响下学期全部课程",
                 "学分费随选课结果自动生成账单", "补选窗口取消", "建议：登录教务系统完成选课并缴费"):
        assert fact in plain
    assert "&lt;A&amp;B&gt;" in html and '<a href="https://example.edu.cn/notice/1">' in html
    assert "…" not in plain


def test_wechat_render_is_a_short_complete_structure():
    lines = render_wechat(NOTICE).splitlines()
    assert 2 <= len(lines) <= 5
    assert lines[0] == f"{LONG_TITLE}：选课 12 月 15 日 18:00 截止，逾期不再补选。"
    assert "补选窗口取消" in lines[1] and "数额：120元/学分" in lines[1]
    assert lines[2] == "建议：登录教务系统完成选课并缴费。"


def test_voice_render_speaks_facts_without_links():
    spoken = render_voice(NOTICE)
    assert "12月15日 18:00" in spoken and "登录教务系统" in spoken and "http" not in spoken


def test_owner_text_keeps_every_bullet_and_the_suggestion():
    _, plain = cards.render_card("gpu1 连不上了", ["已失联 12 分钟", "上面跑着 3 个训练任务", "最后一次心跳 09:18"],
                                 suggestion="检查电源和网络", source="主机监控", at=AT, alert=True)
    text = owner_text(plain, "主机监控")
    assert "…" not in text
    for fact in ("已失联 12 分钟", "上面跑着 3 个训练任务", "最后一次心跳 09:18", "建议：检查电源和网络"):
        assert fact in text
    long = "很长的告警说明" * 40
    assert long in owner_text(cards.render_card("告警", [long], at=AT)[1])


def test_structured_notice_drives_owner_alert_and_is_archived(ctx):
    import asyncio
    message = notice_message(NOTICE, source="mail-watch", severity="alert", topic="ops", dedup_key="test:notice", at=AT)
    request = OpsEventRequest(**{key: message[key] for key in ("severity", "topic", "dedup_key", "source", "notice")},
                              source_label="邮件", text=message["plain_text"])
    result = asyncio.run(ingest_ops_event(ctx, request))
    assert result.alerted
    event = ctx.store.events.require(result.evt_id)
    assert event.payload["notice"]["title"] == LONG_TITLE
    send = ctx.store.sends.list(trace_id=result.bat_id)[0]
    assert send.content[0].text == render_wechat(NOTICE)


def test_old_ops_event_payload_without_notice_is_still_accepted():
    request = OpsEventRequest.model_validate({"dedup_key": "k", "topic": "ops", "source": "fleet", "text": "x",
                                              "severity": "alert"})
    assert request.notice is None


def test_render_card_keeps_every_bullet_and_full_fields():
    bullets = [f"第 {index} 条：" + "详细说明" * 40 for index in range(6)]
    _, plain = cards.render_card("标" * 100, bullets, suggestion="建议：" + "动作" * 80, source="来源" * 30, at=AT)
    lines = plain.splitlines()
    assert lines[0] == "标" * 100
    assert lines[1:7] == [f"• {bullet}" for bullet in bullets]
    assert lines[7] == "建议：" + "动作" * 80 and lines[8].startswith("来源" * 30)


def test_agenda_daily_card_lists_every_row_in_one_card():
    events = [{"time": f"{9 + index}:00", "title": f"活动 {index}"} for index in range(5)]
    _, plain = agenda_watch.daily_card(events, [], [], AT)
    assert [line for line in plain.splitlines() if line.startswith("•")] == [
        f"• 活动 · {9 + index}:00 · 活动 {index}" for index in range(5)]


def test_coding_card_keeps_title_notes_and_extracts_the_blocker():
    title = "把 mail_watch 的发件人显示改成显示名加域名并补齐全部测试用例"
    summary = "迁移脚本已经检查完。\n\n要删除旧的 mails_legacy 表吗？\n1. 直接删除\n2. 先备份再删\n3. 保留"
    notes = [f"阶段 {index}：" + "完成了一部分重构" * 6 for index in range(4)]
    _, plain = cards.render_coding_session("codex", title, summary, needs_input=True, prior_notes=notes, at=AT)
    assert title in plain.splitlines()[0]
    assert all(note in plain for note in notes)
    assert plain.endswith("需要你决定：要删除旧的 mails_legacy 表吗？（可选：直接删除 / 先备份再删 / 保留）")
    assert coding_watch.resolve_title_and_question({"title": title}, "Hypo-Agent")[0] == title
