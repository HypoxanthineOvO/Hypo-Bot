from datetime import UTC, timedelta

import pytest

from hypo_agent import followup
from hypo_agent.config.models import Channel
from hypo_agent.inbox.paired_places import save_paired_places
from hypo_agent.judge.inputs import build_batch_questions, elapsed
from hypo_agent.schema import FollowUp, Task, new_id
from hypo_agent.store.timeline import TimelineItem
from hypo_agent.switchboard import tagging
from .test_cooldown_history import sent
from .test_followup_routing import close, receive


@pytest.mark.parametrize("view", ["assistant", "owner"])
async def test_paired_place_status_combines_both_views(ctx, view):
    cfg = ctx.config.current
    cfg.judges.implementation = "gemini_decisions"
    now = ctx.now()
    batches = {}
    channels = [("qq", "assistant", "bot-room"), ("qq_owner", "owner", "group:room")]
    for channel, role, _ in channels:
        cfg.channels.channels.append(Channel(id=channel, kind="simulated",
            endpoint=f"http://adapter/{channel}", token="fixture", seen_from=role, self_account=f"{role}-qq",
            paired_with="qq_owner" if role == "assistant" else None))
    for channel, role, room in channels:
        event = await receive(ctx, channel=channel, room=room, kind="group", text=role, at=now)
        batch = close(ctx, event)
        batches[role] = batch, event
        start = now - timedelta(minutes=10 if role == "owner" else 4)
        followup.put(ctx, FollowUp(id=new_id("bat"), bat_id=batch.id, place_key=batch.place_key,
            question_evt_id=event.id, probability=.9, tier="normal", timeout_s=3600,
            started_at=start, due_at=start + timedelta(hours=1), created_at=start))
        ctx.store.tasks.put(Task(id=new_id("tsk"), trace_id=batch.id, owner_node="director", title="工作",
                                 brief="内容", status="running", updated_at=now))
    assistant, owner = (batches[role][0].place_key for role in ("assistant", "owner"))
    save_paired_places(ctx.store, assistant, owner)
    sent(ctx, assistant, now - timedelta(minutes=2))
    sent(ctx, owner, now - timedelta(minutes=7))
    sent(ctx, "qq:elsewhere", now)
    batch, event = batches[view]
    tagging.recognize(ctx, batch, [event])
    context = tagging.read_judge_context(ctx, batch, [event], cfg, evaluated_at=now)
    result = build_batch_questions(context, cfg.judges).matter.inputs
    assert result["place_status"] == {"pending_followups": {"count": 2, "oldest_ago": "10m"},
                                      "active_tasks": 2, "assistant_last_spoke_ago": "2m"}


def test_place_status_skips_missing_naive_and_future_times(ctx, monkeypatch):
    now = ctx.now()
    place = "sim_qq:room"
    naive = now.replace(tzinfo=None)
    future = now + timedelta(milliseconds=500)
    valid = (now - timedelta(minutes=3)).astimezone(UTC)
    rows = [TimelineItem(at, place, "assistant", "助手", "") for at in (None, naive, future, valid)]
    monkeypatch.setattr(ctx.switchboard, "last_spoke", lambda key: naive)
    assert tagging._place_status(ctx, place, rows, now) == {"assistant_last_spoke_ago": "3m"}
    assert tagging._place_status(ctx, place, rows[:-1], now) == {}
    assert tagging._place_status(ctx, place, rows, naive) == {}
    assert elapsed(future, now) is None
    assert elapsed(now, now) == "0s"


def test_paired_history_when_speech_query_unavailable(ctx, monkeypatch):
    cfg = ctx.config.current
    cfg.channels.channels.append(Channel(id="qq_owner", kind="simulated", endpoint="http://adapter/qq_owner",
        token="fixture", seen_from="owner", self_account="owner-qq"))
    assistant, owner = "sim_qq:bot-room", "qq_owner:group:room"
    save_paired_places(ctx.store, assistant, owner)
    now = ctx.now()
    sent(ctx, assistant, now - timedelta(minutes=6))
    monkeypatch.setattr(ctx.switchboard, "last_spoke", lambda key: None)
    assert tagging._place_status(ctx, owner, [], now) == {"assistant_last_spoke_ago": "6m"}
