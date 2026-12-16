from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from adapters.readonly_real import ReadError
from adapters.readonly_real.works_write import CompleteArgs, SubtaskUpsertArgs
from hypo_agent.ops_notify import DeliveryResult
from hypo_agent.config.models import PulseConfig
from hypo_agent.proactive.llm import LlmResponse
from hypo_agent.proactive.pulse import PulsePlan, apply_plan, coding_session_activity, recent_signals, run_pulse, works_signals
from hypo_agent.proactive.state import State
from hypo_agent.schema import Event
from hypo_agent.store import Store


AT = datetime(2026, 11, 24, 15, tzinfo=timezone.utc)


def test_recent_signals_retains_quiet_conversations_and_owner_messages(tmp_path):
    start = AT - timedelta(hours=2)
    rows = []

    def append(text, *, place_id="flood", title="活跃群", kind="group", from_self=False, session_turn=None):
        index = len(rows)
        received_at = start + timedelta(seconds=index)
        event = Event(
            id=f"evt_{index}", kind="message", bat_id="bat_signals",
            dedup_key=f"ops:coding:DemoHost:dsh:session-1:turn-{session_turn}" if session_turn else f"msg:{index}",
            occurred_at=received_at, received_at=received_at,
            channel_id="ops" if session_turn else "wechat_owner",
            seen_from="assistant" if session_turn else "owner", from_self=from_self,
            sender={"account": "coding-watch" if session_turn else "account", "display_name": "发言人"},
            place={"id": place_id, "kind": kind, "title": title},
            content=[{"type": "text", "text": text}],
        )
        rows.append((event.id, event.model_dump_json()))
        return received_at

    append("可以把视频发来了", place_id="operator", title="B站AI分区运营美元", kind="direct")
    append("已上传", place_id="operator", title="B站AI分区运营美元", kind="direct", from_self=True)
    append("明天 10:00 可以", place_id="", title="示例教练", kind="direct")
    append("旧群消息中的本人确认", from_self=True)
    append("资料群确认", place_id="quiet_group", title="资料群")
    append("补丁已提交并验证通过", session_turn=1)
    append("等待后续安排", session_turn=2)
    for index in range(5_000):
        group = index % 36
        last_valid = append(f"群消息 {index}", place_id=f"flood-{group}" if group else "flood")
    for index in range(510):
        append(("[表情]", " [动画表情]\t", " \t ")[index % 3])
    store = Store(tmp_path)
    try:
        store.db.executemany("INSERT INTO events(id, data) VALUES (?, ?)", rows)
        store.db.commit()
        events, has_new = recent_signals(tmp_path / "core.db", start - timedelta(seconds=1), AT, last_valid)
        _, after_last_message = recent_signals(tmp_path / "core.db", start - timedelta(seconds=1), AT, AT)
    finally:
        store.close()

    assert has_new is True and after_last_message is False
    assert len(events) == 280
    assert [datetime.fromisoformat(event["at"]) for event in events] == sorted(
        datetime.fromisoformat(event["at"]) for event in events)
    by_text = {event["text"]: event for event in events}
    assert by_text["可以把视频发来了"]["place"] == "B站AI分区运营美元"
    assert by_text["明天 10:00 可以"]["place"] == "示例教练"
    assert by_text["已上传"]["owner"] is True
    assert by_text["旧群消息中的本人确认"]["owner"] is True
    assert "资料群确认" in by_text
    assert all(f"群消息 {index}" in by_text for index in range(4_992, 5_000))
    assert all(event["text"].strip() not in ("", "[表情]", "[动画表情]") for event in events)
    coding, = [event for event in events if event["channel"] == "ops"]
    assert "等待后续安排" in coding["text"]
    assert coding["previous_turn"]["text"] == "补丁已提交并验证通过"


def test_coding_signals_and_activity_keep_quiet_session_after_busy_session(tmp_path):
    start = AT - timedelta(hours=1)
    rows = []
    for sid, count in (("quiet", 2), ("busy", 650)):
        for turn in range(count):
            index = len(rows)
            at = start + timedelta(seconds=index + 1)
            event = Event(
                id=f"evt_{index}", kind="message", bat_id="bat_coding",
                dedup_key=f"ops:coding:DemoHost:dsh:{sid}:turn-{turn}",
                occurred_at=at, received_at=at, channel_id="ops",
                sender={"account": "coding-watch", "display_name": "Coding Watch"},
                content=[{"type": "text", "text": f"{sid} turn {turn}"}],
            )
            rows.append((event.id, event.model_dump_json()))
    store = Store(tmp_path)
    try:
        store.db.executemany("INSERT INTO events(id, data) VALUES (?, ?)", rows)
        store.db.commit()
        path = tmp_path / "core.db"
        signals, has_new = recent_signals(path, start, AT, start)
        latest_at, activity = coding_session_activity(path, start, AT)
    finally:
        store.close()

    assert has_new is True
    assert latest_at == start + timedelta(seconds=652)
    assert set(activity) == {"quiet", "busy"}
    assert activity["quiet"]["last_at"] == start + timedelta(seconds=2)
    by_session = {signal["coding_session_id"]: signal for signal in signals}
    assert set(by_session) == {"quiet", "busy"}
    assert by_session["quiet"]["text"].endswith("quiet turn 1")
    assert by_session["quiet"]["previous_turn"]["text"] == "quiet turn 0"
    assert by_session["busy"]["previous_turn"]["text"] == "busy turn 648"
    assert "650 轮推送" in by_session["busy"]["text"]


def test_works_signals_includes_checklists_series_and_semantic_match_context():
    data = {
        "projects": [],
        "subtasks": {"draft": {"text": "写 skill", "done": True},
                     "review": {"text": "重评素材", "done": False},
                     "unlinked": {"text": "无引用", "done": False}},
        "tasks": [
            {"id": "old", "date": "2026-11-22", "title": "视频更新", "done": True, "sub": ["draft", "review"],
             "carriedTo": "2026-11-24", "notes": "已上传上一版"},
            {"id": "current", "date": "2026-11-24", "title": "视频更新", "origin": "old",
             "sub": ["draft", "missing", "review"],
             "carriedTo": "2026-11-25"},
            {"id": "cancelled", "date": "2026-11-25", "title": "视频更新", "origin": "old", "abandoned": True},
        ],
        "events": [{"id": "lesson", "date": "2026-11-20", "title": "乒乓球课", "notes": "已和教练确认"}],
        "deadlines": [{"id": "homework", "date": "2026-12-08", "title": "交作业", "resolved": True}],
    }
    agenda = works_signals(SimpleNamespace(plan=lambda: ({}, data)), AT, include_devices=False)
    item = next(task for task in agenda["tasks"] if task["id"] == "current")
    assert item["origin"] == "old" and item["carriedTo"] == "2026-11-25"
    assert item["sub"] == ["draft", "review"]
    assert agenda["series"] == {"old": ["2026-11-22", "2026-11-24"]}
    assert agenda["subtasks"] == {"draft": {"text": "写 skill", "done": True},
                                  "review": {"text": "重评素材", "done": False}}
    matches = agenda["dedup_candidates"]
    assert matches["tasks"][0]["notes"] == "已上传上一版"
    assert matches["tasks"][0]["sub"] == item["sub"]
    assert all("subtasks" not in task and "series_dates" not in task for task in agenda["tasks"] + matches["tasks"])
    assert matches["events"][0]["notes"] == "已和教练确认"
    assert matches["deadlines"][0]["id"] == "homework"


def test_works_signals_compacts_twenty_shared_subtasks_across_twenty_two_days():
    first_day = AT.date() - timedelta(days=7)
    dates = [(first_day + timedelta(days=index)).isoformat() for index in range(22)]
    subtasks = {f"stage_{index:02}": {"text": f"第 {index} 项 " + "细节" * 60, "done": index % 2 == 0}
                for index in range(20)}
    root = "task_0"
    tasks = [
        {"id": f"task_{index}", "origin": root, "date": date, "title": "跨日任务", "sub": list(subtasks)}
        for index, date in enumerate(dates)
    ]
    tasks[0].pop("origin")
    tasks[0]["done"] = True
    data = {"tasks": tasks, "subtasks": subtasks, "projects": [], "events": [], "deadlines": []}

    agenda = works_signals(SimpleNamespace(plan=lambda: ({}, data)), AT, include_devices=False)
    rows = agenda["tasks"] + agenda["dedup_candidates"]["tasks"]
    assert len(rows) == 22
    assert all(row["origin"] == root and row["sub"] == list(subtasks) for row in rows)
    assert agenda["subtasks"] == subtasks
    assert agenda["series"] == {root: dates}
    encoded = json.dumps(agenda, ensure_ascii=False).encode()
    assert len(encoded) < 20_000
    assert all(encoded.count(sub["text"].encode()) == 1 for sub in subtasks.values())


async def test_apply_plan_routes_subtasks_and_event_completion_with_receipts(tmp_path):
    plan = PulsePlan.model_validate({
        "owner_state": {},
        "direct_writes": [
            {"action": "upsert_subtask", "args": {"task_id": "video", "text": "重评素材"}},
            {"action": "complete_item", "args": {"section": "events", "id": "pilates"}},
            {"action": "complete_task", "args": {"section": "events", "id": "pilates"}},
        ],
    })
    works = SimpleNamespace(
        upsert_subtask=Mock(return_value={"applied": [["subtasks", "stage"]], "created": True,
                                         "title": "重评素材", "opId": "pulse_sub", "conflicts": 0}),
        complete=Mock(return_value={"applied": [["events", "pilates"]], "created": False,
                                    "title": "普拉提课", "opId": "pulse_event", "conflicts": 0}),
    )
    notifier = SimpleNamespace(deliver=AsyncMock(return_value=DeliveryResult(True, True)))
    config = SimpleNamespace(direct_write_enabled=True, receipt_topic="test", ask_owner_channel=None)

    result = await apply_plan(plan, config=config, state=State(tmp_path / "pulse.db"), works=works, notifier=notifier,
                              sender=None, at=AT, job="pulse")

    subtask, = works.upsert_subtask.call_args.args
    assert isinstance(subtask, SubtaskUpsertArgs) and subtask.task_id == "video" and subtask.text == "重评素材"
    works.complete.assert_called_once()
    event, = works.complete.call_args.args
    assert isinstance(event, CompleteArgs) and event.section == "events" and event.id == "pilates"
    assert result["op_ids"] == ["pulse_sub", "pulse_event"]
    assert result["failures"] == ["pulse_invalid_completion_section"]
    notice = notifier.deliver.call_args.kwargs
    assert "重评素材（新增）" in notice["plain_text"] and "普拉提课（完成）" in notice["plain_text"]
    assert [row[0]["callback_data"] for row in notice["reply_markup"]["inline_keyboard"]] == [
        "works_undo:pulse_sub", "works_undo:pulse_event",
    ]


async def test_pulse_reconciles_older_cross_chat_evidence_and_filters_stale_candidates(ctx, tmp_path, monkeypatch):
    date = "2026-11-24"
    data = {
        "projects": [], "events": [],
        "tasks": [
            {"id": "published", "title": "发布教程", "date": date, "done": True},
            {"id": "slides", "title": "整理课件", "date": date, "done": False},
        ],
        "deadlines": [
            {"id": "publish_by", "title": "教程发布截止", "date": date, "taskId": "published"},
            {"id": "slides_by", "title": "课件截止", "date": date, "taskId": "slides"},
            {"id": "review", "title": "人工验收", "date": date, "taskId": "published", "reviewRequired": True},
        ],
    }
    works = SimpleNamespace(plan=lambda: ({}, data), complete=Mock(return_value={
        "applied": [["tasks", "slides"], ["deadlines", "slides_by"]], "created": False,
        "title": "整理课件", "opId": "pulse_slides", "conflicts": 0,
    }))

    for index, (age, channel, place, text, dedup_key) in enumerate([
        (50, "wechat_owner", "team", "窗口之外", "old"),
        (25, "wechat_owner", "team", "周会确认课件可以发出", "group"),
        (20, "qq_owner", "contact", "整理课件已交付", "dm"),
        (10, "ops", "coding", "✅ 重构完成\nDSH · 项目", "ops:coding:host:dsh:closed:turn"),
        (0.2, "ops", "coding", "❓ 需要确认\nDSH · 项目", "ops:coding:host:dsh:waiting:turn"),
    ]):
        happened = AT - timedelta(hours=age)
        ctx.store.events.put(Event(id=f"evt_reconcile_{index}", kind="message", bat_id="bat_reconcile",
            dedup_key=dedup_key, occurred_at=happened, received_at=happened, channel_id=channel,
            payload={"notice": {"facts": ["status=completed" if index == 3 else "status=waiting"]}}
                    if channel == "ops" else None,
            sender={"account": "coding-watch" if channel == "ops" else "owner", "display_name": "发言人"},
            place={"id": place, "kind": "group" if place == "team" else "direct", "title": place},
            seen_from="assistant" if channel == "ops" else "owner", from_self=channel != "ops",
            content=[{"type": "text", "text": text}]))

    monkeypatch.setattr(ctx, "now", lambda: AT - timedelta(hours=12))
    sent = ctx.gate.owner_request("info", "会议改到周五吗？")
    ctx.gate.save_send(sent.model_copy(update={"status": "sent"}), "E4", "测试已发送")
    plan = {
        "owner_state": {},
        "direct_writes": [{"action": "complete_task", "args": {"id": "slides"}}],
        "ask_owner": [
            {"question": "教程发了吗？", "related_title": "教程发布截止"},
            {"question": "课件发了吗？", "related_id": "slides_by", "related_section": "deadlines"},
            {"question": "会议改到周五吗？"},
            {"question": "重构还要继续吗？", "session_id": "closed"},
            {"question": "可以验收教程吗？", "related_id": "review"},
        ],
    }
    model = AsyncMock(return_value=LlmResponse(json.dumps(plan, ensure_ascii=False), "test/plan", "test"))
    sender = AsyncMock(return_value=True)
    notifier = SimpleNamespace(deliver=AsyncMock(return_value=DeliveryResult(True, True)))
    cfg = PulseConfig(enabled=True, state_db_path=str(tmp_path / "pulse-reconcile.db"),
                      ask_owner_channel="sim_wechat", ask_owner_place="owner")
    result = await run_pulse(cfg, {}, checkpoint=True, works=works, notifier=notifier, sender=sender,
                             core_path=ctx.store.path / "core.db", model_invoke=model, at=AT)
    payload = json.loads(model.await_args.args[3])
    historical = {row["text"]: row for row in payload["reconciliation_events"]}
    assert historical["整理课件已交付"]["place_key"] == "qq_owner:contact"
    assert historical["周会确认课件可以发出"]["owner"] is True
    assert "窗口之外" not in historical
    assert payload["recent_sends"][0]["text"] == "会议改到周五吗？"
    assert payload["works"]["deadlines"][0]["linked_task_status"] == "done"
    assert works.complete.call_args.args[0].id == "slides"
    assert result["asked"] == 1 and sender.await_args.args[2] == "可以验收教程吗？"


@pytest.mark.parametrize(("action", "outcome", "failure"), [
    ("complete_task", ReadError("works_human_acceptance_required", 409), None),
    ("complete_task", {"applied": [], "conflicts": 1}, "works_write_conflict"),
    ("upsert_task", {"applied": [["tasks", "slides", "notes"]], "conflicts": 1}, "works_write_conflict"),
])
async def test_pulse_keeps_ask_when_related_write_fails(tmp_path, action, outcome, failure):
    data = {
        "projects": [], "events": [],
        "tasks": [
            {"id": "slides", "title": "整理课件", "date": "2026-11-24", "done": False},
            {"id": "tutorial", "title": "发布教程", "date": "2026-11-24", "done": False},
        ],
        "deadlines": [{"id": "slides_by", "title": "课件截止", "date": "2026-11-24", "taskId": "slides"}],
    }
    successful_write = {"id": "tutorial", "section": "tasks", "title": "发布教程", "created": False,
                        "opId": "pulse_tutorial", "applied": [["tasks", "tutorial"]], "conflicts": 0}
    failed_write = (outcome if isinstance(outcome, ReadError) else
                    {"id": "slides", "section": "tasks", "title": "整理课件", "created": False,
                     "opId": "pulse_slides", **outcome})
    works = SimpleNamespace(
        plan=lambda: ({}, data),
        complete=Mock(side_effect=[failed_write, successful_write] if action == "complete_task" else [successful_write]),
        upsert_task=Mock(return_value=failed_write),
    )
    args = {"id": "slides"}
    if action == "upsert_task":
        args.update(done=True, notes="已发出")
    plan = {
        "owner_state": {},
        "direct_writes": [
            {"action": action, "args": args},
            {"action": "complete_task", "args": {"id": "tutorial"}},
        ],
        "ask_owner": [
            {"question": "课件发了吗？", "related_id": "slides_by", "related_section": "deadlines"},
            {"question": "教程发了吗？", "related_id": "tutorial", "related_section": "tasks"},
        ],
    }
    model = AsyncMock(return_value=LlmResponse(json.dumps(plan, ensure_ascii=False), "test/plan", "test"))
    sender = AsyncMock(return_value=True)
    notifier = SimpleNamespace(deliver=AsyncMock(return_value=DeliveryResult(True, True)))
    config = PulseConfig(enabled=True, state_db_path=str(tmp_path / "pulse.db"),
                         ask_owner_channel="sim_wechat", ask_owner_place="owner")

    result = await run_pulse(config, {}, checkpoint=True, works=works, notifier=notifier, sender=sender,
                             model_invoke=model, signals=lambda *args: ([], True), at=AT)

    assert result["failures"] == ([failure] if failure else [])
    if not failure:
        assert result["awaiting_human_acceptance"] == [{"section": "tasks", "id": "slides"}]
    assert result["asked"] == 1
    sender.assert_awaited_once()
    assert sender.await_args.args[2] == "课件发了吗？"
    assert State(config.state_db_path).watermark("checkpoint") == AT


async def test_pending_pulse_checks_owner_decision_received_after_staging(ctx, tmp_path):
    cfg = PulseConfig(enabled=True, state_db_path=str(tmp_path / "pending-pulse.db"),
                      ask_owner_channel="sim_wechat", ask_owner_place="owner")
    staged_at = AT - timedelta(hours=2)
    state = State(cfg.state_db_path)
    state.stage_pulse("pulse", staged_at, {
        "owner_state": {}, "ask_owner": [{"question": "会议改到周五吗？", "related_title": "会议改期"}],
    })
    replied_at = staged_at + timedelta(minutes=30)
    ctx.store.events.put(Event(id="evt_owner_decision", kind="message", bat_id="bat_new_decision",
        dedup_key="group:owner:decision", occurred_at=replied_at, received_at=replied_at,
        channel_id="qq_owner", seen_from="owner", from_self=True,
        place={"id": "other_group", "kind": "group", "title": "讨论群"},
        content=[{"type": "text", "text": "已和组员确定改到周五。"}]))
    model = AsyncMock(return_value=LlmResponse('{"skip":[0]}', "test/plan", "test"))
    sender = AsyncMock()
    works = SimpleNamespace(plan=lambda: ({}, {key: [] for key in ("projects", "tasks", "events", "deadlines")}))

    result = await run_pulse(cfg, {}, works=works, sender=sender, core_path=ctx.store.path / "core.db",
                             model_invoke=model, at=AT)

    payload = json.loads(model.await_args.args[3])
    assert payload["events"][0]["place_key"] == "qq_owner:other_group"
    assert payload["asks"] == [{"index": 0, "question": "会议改到周五吗？", "related_title": "会议改期"}]
    assert result["asked"] == 0 and state.pulse_plan("pulse") is None
    sender.assert_not_awaited()


@pytest.mark.parametrize("flag", ["reviewRequired", "humanAcceptanceRequired"])
async def test_checkpoint_waits_for_review_and_deduplicates_racing_writes(tmp_path, ctx, flag):
    import httpx
    from hypo_agent.duty import Duty
    from hypo_agent.proactive.works_client.config import Settings
    from hypo_agent.proactive.works_client.works import Works

    reads = []

    def respond(request):
        assert request.method == "GET" and request.url.path == "/api/state"
        reads.append(request.method)
        # The flag appears between the planner's snapshot and the atomic write.
        task = {"id": "slides", "date": "2026-11-24", "title": "课件", flag: len(reads) > 1}
        return httpx.Response(200, json={"revision": 1, "data": {
            "schemaVersion": 1, "tasks": [task], "events": [], "deadlines": [], "projects": []}})

    works = Works(Settings(), transport=httpx.MockTransport(respond), state_dir=tmp_path)
    plan = {"owner_state": {}, "direct_writes": [
        {"action": "complete_task", "args": {"id": "slides"}},
        {"action": "complete_item", "args": {"id": "slides", "section": "tasks"}},
        {"action": "upsert_task", "args": {"date": "2026-11-24", "title": "课件", "done": True}},
    ]}
    model = AsyncMock(return_value=LlmResponse(json.dumps(plan), "test/plan", "test"))
    config = PulseConfig(enabled=True, include_devices=False, state_db_path=str(tmp_path / "pulse.db"))
    for hour in (0, 1):
        result = await run_pulse(config, {}, checkpoint=True, works=works, signals=lambda *_: ([], True),
                                 model_invoke=model, at=AT + timedelta(hours=hour))
        assert not result["op_ids"] and not result["failures"]
        assert result["awaiting_human_acceptance"] == [{"section": "tasks", "id": "slides"}]
        health = {"consecutive_failures": 2}
        Duty(ctx).finish_slot("proactive_checkpoint", health, "system", result)
        assert health["consecutive_failures"] == 0
        assert health["awaiting_human_acceptance"] == result["awaiting_human_acceptance"]
    assert len(reads) == 3
