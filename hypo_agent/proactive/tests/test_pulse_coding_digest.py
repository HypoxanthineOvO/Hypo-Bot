"""Verify coding-session checkpoint digest, active-desktop suppression, and provider filtering."""
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from hypo_agent.ops_notify import DeliveryResult
from hypo_agent.config.models import PulseConfig
from hypo_agent.ops_notify.cards import coding_notice
from hypo_agent.proactive.llm import LlmResponse
from hypo_agent.proactive.pulse import coding_session_activity, run_pulse
from hypo_agent.schema import Event
from hypo_agent.store import Store

SHANGHAI = ZoneInfo("Asia/Shanghai")
AT = datetime(2026, 11, 25, 18, 30, tzinfo=SHANGHAI)
EMPTY_WORKS = SimpleNamespace(plan=lambda: ({}, {"projects": [], "tasks": [], "events": [], "deadlines": []}))


def _put_coding_event(store: Store, *, event_id: str, provider: str, sid: str, turn: int,
                      occurred_at: datetime, text: str, project="", title="", status="running") -> None:
    stamp = occurred_at.isoformat()
    ev = Event(
        id=event_id,
        kind="message",
        dedup_key=f"ops:coding:DemoHost:{provider}:{sid}:turn-{turn}",
        occurred_at=stamp,
        received_at=stamp,
        channel_id="ops",
        seen_from="assistant",
        sender={"account": "coding-watch", "display_name": f"编程会话 · {provider.upper()}"},
        place={"id": "projects", "kind": "direct", "title": "项目与代码"},
        content=[{"type": "text", "text": text}],
        payload={"notice": coding_notice(provider=provider, session_id=sid, title=title, project=project,
                                         status=status, host="DemoHost")},
        passive_system=True,
        bat_id=f"bat_{event_id}",
    )
    store.db.execute("INSERT INTO events(id, data) VALUES (?, ?)", (ev.id, ev.model_dump_json()))


def _digest_config(tmp_path, core_path, *, mode="checkpoint_digest"):
    return PulseConfig(
        enabled=True,
        model="p/plan",
        checkpoint_model="p/plan",
        ask_owner_channel="wechat",
        ask_owner_place="wechat:owner",
        coding_nudge_mode=mode,
        coding_active_suppress_minutes=60,
        coding_stale_min_minutes=120,
        coding_exclude_providers=["antigravity"],
        core_db_path=str(core_path),
        state_db_path=str(tmp_path / "pulse.db"),
    )


@pytest.mark.asyncio
async def test_hourly_pulse_suppresses_coding_asks_but_sends_normal_asks(tmp_path):
    store = Store(tmp_path / "core")
    try:
        _put_coding_event(
            store,
            event_id="evt_dsh_1",
            provider="dsh",
            sid="session-dsh-1",
            turn=1,
            occurred_at=AT - timedelta(minutes=20),
            text="✅ Remotion新视觉主题小样设计\nDSH · 星图工坊 · DemoHost · 18:10\n卡在选冷色还是暖色",
        )
        store.db.commit()

        sender = AsyncMock(return_value=True)
        notifier = SimpleNamespace(deliver=AsyncMock(return_value=DeliveryResult(True, True)))
        cfg = _digest_config(tmp_path, store.path / "core.db")

        async def model(_spec, _providers, _sys, _user, **_kw):
            return LlmResponse(json.dumps({
                "owner_state": {"mode": "rest", "focus": "外出休息", "evidence": ["长时间未操作"]},
                "direct_writes": [],
                "ask_owner": [
                    {"question": "正刊微光选冷色还是暖色？", "related_title": "星图工坊 · Remotion小样",
                     "session_id": "session-dsh-1"},
                    {"question": "今天乒乓球课 9500 元学费交了吗？", "related_title": "交乒乓球学费"},
                ],
            }, ensure_ascii=False), "m", "p")

        res = await run_pulse(cfg, {}, works=EMPTY_WORKS, notifier=notifier, sender=sender,
                              core_path=store.path / "core.db", model_invoke=model, at=AT)
        assert res["asked"] == 1
        assert res["coding_digest_count"] == 0
        sender.assert_awaited_once()
        assert sender.await_args.args[2] == "今天乒乓球课 9500 元学费交了吗？"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_checkpoint_suppresses_coding_digest_when_owner_is_active_or_coding(tmp_path):
    # Case 1: Recent coding-watch activity within 60m -> suppressed even if stalled session > 2h exists
    store1 = Store(tmp_path / "core1")
    try:
        _put_coding_event(
            store1, event_id="evt_old", provider="dsh", sid="session-old", turn=1,
            occurred_at=AT - timedelta(hours=3),
            text="✅ Remotion视觉小样\nDSH · 星图工坊 · DemoHost · 15:30\n等选色调",
        )
        _put_coding_event(
            store1, event_id="evt_recent", provider="antigravity", sid="agy-recent", turn=2,
            occurred_at=AT - timedelta(minutes=25),
            text="✅ 推送改造\nAntigravity · Hypo-Agent · DemoHost · 18:05\n还在跑测试",
        )
        store1.db.commit()

        sender = AsyncMock(return_value=True)
        notifier = SimpleNamespace(deliver=AsyncMock(return_value=DeliveryResult(True, True)))
        cfg = _digest_config(tmp_path / "c1", store1.path / "core.db")
        (tmp_path / "c1").mkdir(exist_ok=True)

        async def idle_model(_spec, _providers, _sys, _user, **_kw):
            return LlmResponse(json.dumps({
                "owner_state": {"mode": "mixed", "focus": "多线进行中", "evidence": ["刚在电脑前"]},
                "direct_writes": [],
                "ask_owner": [{"question": "选冷色还是暖色？", "related_title": "Remotion", "session_id": "session-old"}],
            }, ensure_ascii=False), "m", "p")

        res1 = await run_pulse(cfg, {}, checkpoint=True, works=EMPTY_WORKS, notifier=notifier,
                               sender=sender, core_path=store1.path / "core.db", model_invoke=idle_model, at=AT)
        assert res1["asked"] == 0 and res1["coding_digest_count"] == 0
        assert sender.await_count == 0
    finally:
        store1.close()

    # Case 2: owner_state.mode == "coding" -> suppressed even without recent coding_watch events in window
    store2 = Store(tmp_path / "core2")
    try:
        _put_coding_event(
            store2, event_id="evt_old2", provider="dsh", sid="session-old2", turn=1,
            occurred_at=AT - timedelta(hours=4),
            text="✅ Remotion视觉小样\nDSH · 星图工坊 · DemoHost · 14:30\n等选色调",
        )
        store2.db.commit()

        sender2 = AsyncMock(return_value=True)
        notifier2 = SimpleNamespace(deliver=AsyncMock(return_value=DeliveryResult(True, True)))
        (tmp_path / "c2").mkdir(exist_ok=True)
        cfg2 = _digest_config(tmp_path / "c2", store2.path / "core.db")

        async def coding_model(_spec, _providers, _sys, _user, **_kw):
            return LlmResponse(json.dumps({
                "owner_state": {"mode": "coding", "focus": "改代码", "evidence": ["终端活跃"]},
                "direct_writes": [],
                "ask_owner": [{"question": "选冷色还是暖色？", "related_title": "Remotion", "session_id": "session-old2"}],
            }, ensure_ascii=False), "m", "p")

        res2 = await run_pulse(cfg2, {}, checkpoint=True, works=EMPTY_WORKS, notifier=notifier2,
                               sender=sender2, core_path=store2.path / "core.db", model_invoke=coding_model, at=AT)
        assert res2["asked"] == 0 and res2["coding_digest_count"] == 0
        assert sender2.await_count == 0
    finally:
        store2.close()


@pytest.mark.asyncio
async def test_checkpoint_sends_one_digest_excluding_antigravity_and_fresh_sessions_and_dedups(tmp_path):
    store = Store(tmp_path / "core")
    try:
        # 1. Stalled DSH session #1 (3.5h old) -> included
        _put_coding_event(
            store, event_id="evt_s1", provider="dsh", sid="session-remotion", turn=20,
            occurred_at=AT - timedelta(hours=3, minutes=30),
            text="正刊微光风格确认", project="星图工坊", title="Remotion新视觉主题小样设计",
        )
        # 2. Stalled DSH session #2 (4h old) -> included
        _put_coding_event(
            store, event_id="evt_s2", provider="dsh", sid="session-poetry", turn=18,
            occurred_at=AT - timedelta(hours=4),
            text="等确认骨架", project="诗词评测", title="诗词评测v2.0四段骨架",
        )
        # 3. Antigravity session (3h old) -> excluded by provider filter
        _put_coding_event(
            store, event_id="evt_agy", provider="antigravity", sid="agy-step-1", turn=10,
            occurred_at=AT - timedelta(hours=3),
            text="⏳ Admin API UI 优化\nAntigravity · Demo-Web · DemoHost · 15:30\n上线确认",
        )
        # 4. Fresh DSH session (90m old < 120m threshold) -> excluded as not stale enough
        _put_coding_event(
            store, event_id="evt_fresh", provider="dsh", sid="session-fresh", turn=3,
            occurred_at=AT - timedelta(minutes=90),
            text="仓库确认", project="课程助手", title="CS101A 同步脚本",
        )
        store.db.commit()

        core_db_path = store.path / "core.db"
        latest_any, meta = coding_session_activity(core_db_path, AT - timedelta(hours=12), AT)
        assert latest_any == (AT - timedelta(minutes=90)).astimezone(timezone.utc)
        assert meta["session-remotion"]["project"] == "星图工坊"
        assert meta["session-remotion"]["title"] == "Remotion新视觉主题小样设计"

        sender = AsyncMock(return_value=True)
        notifier = SimpleNamespace(deliver=AsyncMock(return_value=DeliveryResult(True, True)))
        cfg = _digest_config(tmp_path, core_db_path)

        async def checkpoint_model(_spec, _providers, _sys, _user, **_kw):
            return LlmResponse(json.dumps({
                "owner_state": {"mode": "rest", "focus": "外出不在电脑前", "evidence": ["90 分钟无活跃操作"]},
                "direct_writes": [],
                "ask_owner": [
                    {"question": "正刊微光选冷色还是暖色？", "related_title": "Remotion", "session_id": "session-remotion"},
                    {"question": "第4期诗词四段研究骨架可以直接开工吗？", "related_title": "诗词骨架", "session_id": "session-poetry"},
                    {"question": "Demo-Web 可以正式上线吗？", "related_title": "Demo-Web", "session_id": "agy-step-1"},
                    {"question": "CS101A 对接公开还是私有仓库？", "related_title": "CS101A", "session_id": "session-fresh"},
                ],
            }, ensure_ascii=False), "m", "p")

        res1 = await run_pulse(cfg, {}, checkpoint=True, works=EMPTY_WORKS, notifier=notifier,
                              sender=sender, core_path=core_db_path, model_invoke=checkpoint_model, at=AT)
        assert res1["asked"] == 1
        assert res1["coding_digest_count"] == 2
        sender.assert_awaited_once()
        sent_text = sender.await_args.args[2]
        assert "当前有 2 个编程会话挂着等你拍板：" in sent_text
        assert "1. 星图工坊 · Remotion新视觉主题小样设计 — 正刊微光选冷色还是暖色" in sent_text
        assert "2. 诗词评测 · 诗词评测v2.0四段骨架 — 第4期诗词四段研究骨架可以直接开工吗" in sent_text
        assert "Demo-Web" not in sent_text
        assert "CS101A" not in sent_text
        assert "直接回编号" in sent_text

        # Second checkpoint 2 hours later: remotion & poetry are deduped, while session-fresh has now crossed 120m stale
        chat_at = (AT + timedelta(minutes=30)).isoformat()
        store.db.execute(
            "INSERT INTO events(id, data) VALUES (?, ?)",
            (
                "evt_chat_1",
                Event(
                    id="evt_chat_1", kind="message", dedup_key="msg:chat1",
                    occurred_at=chat_at, received_at=chat_at, channel_id="wechat",
                    seen_from="assistant", content=[{"type": "text", "text": "群里随便聊了句"}],
                    bat_id="bat_chat1",
                ).model_dump_json(),
            ),
        )
        store.db.commit()
        res2 = await run_pulse(cfg, {}, checkpoint=True, works=EMPTY_WORKS, notifier=notifier,
                              sender=sender, core_path=core_db_path, model_invoke=checkpoint_model,
                              at=AT + timedelta(hours=2))
        assert res2["asked"] == 1 and res2["coding_digest_count"] == 1
        sent_text_2 = sender.await_args.args[2]
        assert "课程助手 · CS101A 同步脚本" in sent_text_2
        assert "Remotion" not in sent_text_2 and "诗词评测" not in sent_text_2

        # Third checkpoint 1 hour later: all stalled DSH sessions were already asked within 24h -> skipped
        chat_at_2 = (AT + timedelta(hours=2, minutes=15)).isoformat()
        store.db.execute(
            "INSERT INTO events(id, data) VALUES (?, ?)",
            (
                "evt_chat_2",
                Event(
                    id="evt_chat_2", kind="message", dedup_key="msg:chat2",
                    occurred_at=chat_at_2, received_at=chat_at_2, channel_id="wechat",
                    seen_from="assistant", content=[{"type": "text", "text": "又聊了一句"}],
                    bat_id="bat_chat2",
                ).model_dump_json(),
            ),
        )
        store.db.commit()
        res3 = await run_pulse(cfg, {}, checkpoint=True, works=EMPTY_WORKS, notifier=notifier,
                              sender=sender, core_path=core_db_path, model_invoke=checkpoint_model,
                              at=AT + timedelta(hours=3))
        assert res3["asked"] == 0 and res3["coding_digest_count"] == 0
        assert sender.await_count == 2
    finally:
        store.close()
