"""主动计划追问：同一件事换个说法也不重复问，不同的事（周三/周五）照常问。"""
from datetime import datetime, timedelta, timezone

from types import SimpleNamespace
from unittest.mock import AsyncMock

from hypo_agent.ops_notify import DeliveryResult
from hypo_agent.proactive.llm import LlmResponse
from hypo_agent.proactive.pulse import PulsePlan, _deliver_receipt, apply_plan, run_pulse
from hypo_agent.proactive.state import State, _ask_norm, ask_similarity, question_key

AT = datetime(2026, 11, 25, 4, 0, tzinfo=timezone.utc)


def test_similarity_treats_paraphrase_as_same_and_numbers_as_different():
    assert ask_similarity(_ask_norm("同学甲 /cold 数据迁移"), _ask_norm("同学甲数据迁移到 /cold")) >= 0.55
    assert ask_similarity(_ask_norm("CS101A 周三课件交付"), _ask_norm("CS101A 周五课件交付")) == 0
    assert ask_similarity(_ask_norm("CPA 直连方案上线"), _ask_norm("同学甲 /cold 数据迁移")) < 0.55


def test_similar_asked_recently_respects_window_and_skips_coding_keys(tmp_path):
    state = State(str(tmp_path / "state.db"))
    state.record_ask(question_key("q", "同学甲 /cold 数据迁移"), "同学甲 /cold 数据迁移", AT, "k1")
    state.record_ask(question_key("s", "coding:abc"), "coding:abc", AT, "k2")
    assert state.similar_asked_recently("同学甲 /cold 数据迁移", AT + timedelta(hours=3), 24)
    assert not state.similar_asked_recently("同学甲数据迁移到 /cold", AT + timedelta(hours=3), 24)
    assert not state.similar_asked_recently("同学甲数据迁移到 /cold", AT + timedelta(hours=30), 24)
    assert not state.similar_asked_recently("CS101A 周五课件交付", AT + timedelta(hours=3), 24)
    assert not state.similar_asked_recently("coding:abc", AT + timedelta(hours=1), 24)


async def test_pulse_receipt_is_retried_without_blocking_wechat(tmp_path):
    from hypo_agent.config.models import PulseConfig

    cfg = PulseConfig(enabled=True, state_db_path=str(tmp_path / "pulse.db"),
                      ask_owner_channel="wechat", ask_owner_place="owner")
    state = State(cfg.state_db_path)
    plan = PulsePlan.model_validate({"owner_state": {}, "recap_summary": "当日摘要", "ask_owner": [
        {"question": "要发送记录吗？", "related_id": "task_a", "related_title": "发送记录"},
        {"question": "改到明天发送记录吗？", "related_id": "task_a", "related_title": "明天发送"},
        {"question": "要发送记录吗？", "related_id": "task_b", "related_title": "发送记录"},
    ]})
    notifier = SimpleNamespace(deliver=AsyncMock(side_effect=[
        DeliveryResult(False, True), DeliveryResult(True, True),
    ]))
    sender = AsyncMock(return_value=True)
    result = await apply_plan(plan, config=cfg, state=state, works=None, notifier=notifier,
                              sender=sender, at=AT, job="recap")
    assert result["failures"] == ["pulse_receipt_unconfirmed"]
    assert result["asked"] == 2
    assert len({call.args[-1] for call in sender.await_args_list}) == 2
    assert len(state.pulse_receipts()) == 1

    await run_pulse(cfg, {}, works=SimpleNamespace(), notifier=notifier, sender=sender, at=AT + timedelta(hours=1),
                    signals=lambda *args: ([], False))
    assert not state.pulse_receipts() and sender.await_count == 2
    assert notifier.deliver.await_args_list[0] == notifier.deliver.await_args_list[1]


async def test_pending_asks_survive_bad_review_and_advance_watermark(tmp_path, monkeypatch):
    from hypo_agent.config.models import PulseConfig
    from hypo_agent.proactive import pulse

    cfg = PulseConfig(enabled=True, state_db_path=str(tmp_path / "pulse.db"),
                      ask_owner_channel="wechat", ask_owner_place="owner")
    state = State(cfg.state_db_path)
    plan = PulsePlan.model_validate({"owner_state": {}, "ask_owner": [{"question": "明天要确认出行吗？"}]})
    state.stage_pulse("pulse", AT, plan.model_dump())
    later = AT + timedelta(minutes=30)
    path = tmp_path / "core.db"
    with pulse.core_db(path, "rwc") as db:
        db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    monkeypatch.setattr(pulse, "recent_signals", lambda *args: ([{"received_at": later.isoformat()}], True))
    works = SimpleNamespace(plan=lambda: (0, {"projects": [], "tasks": [], "events": [], "deadlines": []}))
    model = AsyncMock(return_value=LlmResponse('{"skip": ["0"]}', "test", "fixture"))
    sender = AsyncMock(return_value=True)

    result = await run_pulse(cfg, {}, works=works, core_path=path, model_invoke=model, sender=sender, at=later)
    assert result["asked"] == 1
    assert state.pulse_plan("pulse") is None and state.watermark("pulse") == AT
    sender.assert_awaited_once()


async def test_pulse_archive_only_receipt_leaves_no_retry(tmp_path):
    state = State(str(tmp_path / "state.db"))
    payload = {"severity": "info"}
    state.stage_pulse_receipt("archive", payload)
    notifier = SimpleNamespace(deliver=AsyncMock(return_value=DeliveryResult(False, True, tg_required=False)))
    assert await _deliver_receipt(state, notifier, "archive", payload)
    assert not state.pulse_receipts()
