from datetime import timedelta

import pytest

from hypo_agent.schema import AgentError, ToolInvocation, new_id
from .test_pre_effect_recovery import restart


@pytest.fixture
def schedule(ctx, active_delivery, monkeypatch):
    node, delivery = active_delivery
    now = ctx.now().astimezone(ctx.timezone())
    monkeypatch.setattr(ctx, "now", lambda: now)

    async def call(name, **args):
        invocation = ToolInvocation(dlv_id=delivery.id, tool_call_id=new_id("tsk"), name=name, arguments=args)
        result = await ctx.tools.invoke(node.id, invocation)
        task = ctx.store.tasks.require(result["task"]["id"])
        assert task.model_dump(mode="json") == result["task"]
        return task

    return call


@pytest.mark.asyncio
@pytest.mark.parametrize("executor", [None, {"kind": "codex"}])
async def test_reschedule_and_clear(ctx, schedule, executor):
    now = ctx.now()
    later = now + timedelta(minutes=5)
    task = await schedule("task.open", title="提醒", brief="给本人发消息", due=now.isoformat(), executor=executor)
    assert task.due == now
    await ctx.duty.expirations(now)
    args = dict(tsk_id=task.id, status="running")
    task = await schedule("task.update", **args, due=later.isoformat())
    assert task.due == later
    await ctx.duty.expirations(now)
    assert len(ctx.store.events.list(kind="timer")) == 1
    await ctx.duty.expirations(later)
    assert len(ctx.store.events.list(kind="timer")) == 2
    task = await schedule("task.update", **args, clear_due=True)
    assert task.due is None
    task = await schedule("task.update", **args, repeat_every_s=60, repeat_until=later.isoformat())
    assert task.due == now + timedelta(minutes=1) and task.repeat_until == later
    task = await schedule("task.update", **args, clear_due=True)
    assert task.due is None and task.repeat_every_s == 60
    task = await schedule("task.update", **args, last_note="仅更新进度")
    assert task.due is None and task.repeat_every_s == 60
    task = await schedule("task.update", **args, repeat_every_s=120)
    assert task.due == now + timedelta(minutes=2)
    task = await schedule("task.update", **args, clear_due=True, repeat_every_s=180)
    assert task.due is None and task.repeat_every_s == 180
    task = await schedule("task.update", **args, clear_repeat=True)
    assert task.due is task.repeat_every_s is task.repeat_until is None


@pytest.mark.asyncio
async def test_periodic_recovery_and_last_tick(ctx, schedule):
    minute = timedelta(minutes=1)
    now = ctx.now()
    end = now + 6 * minute
    task = await schedule("task.open", title="巡检", brief="报告给本人", repeat_every_s=60, repeat_until=end.isoformat())
    assert task.due == now + minute
    for count, (elapsed, upcoming) in enumerate([(minute, now + 2 * minute),
            (5.5 * minute, end), (6 * minute, None)], start=1):
        if count == 2:
            await restart(ctx)
        at = now + elapsed
        await ctx.duty.expirations(at)
        await ctx.duty.expirations(at)
        events = ctx.store.events.list(kind="timer")
        assert len(events) == count
        assert events[-1].dedup_key == f"task_due:{task.id}:{task.due.isoformat()}"
        assert events[-1].payload == {"to": task.owner_node, "type": "task_due", "tsk_id": task.id,
            "title": task.title, "brief": task.brief, "next_due": upcoming.isoformat() if upcoming else None}
        task = ctx.store.tasks.require(task.id)
        assert task.due == upcoming and task.updated_at == at
    assert task.repeat_every_s is task.repeat_until is None
    await ctx.duty.expirations(end + minute)
    assert len(ctx.store.events.list(kind="timer")) == 3


@pytest.mark.asyncio
async def test_invalid_schedule(ctx, schedule):
    now = ctx.now().isoformat()
    with pytest.raises(AgentError) as error:
        await schedule("task.open", title="巡检", brief="测试", repeat_every_s=60, repeat_until=now)
    assert error.value.error.message == "周期任务的结束时间早于首次触发时间"
    assert not ctx.store.tasks.list()
    for args in (dict(clear_due=True, due=now), dict(clear_repeat=True, repeat_every_s=60),
                 dict(clear_repeat=True, repeat_until=now), dict(repeat_every_s=59), dict(repeat_every_s=2592001)):
        with pytest.raises(AgentError) as error:
            await schedule("task.update", tsk_id="tsk_test", status="running", **args)
        assert error.value.error.code == "invalid_request"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["done", "failed", "timed_out", "reschedule", "pause", "interval", "extend", "note"])
async def test_update_during_expiration(ctx, schedule, monkeypatch, change):
    now = ctx.now()
    later = now + timedelta(minutes=10)
    task = await schedule("task.open", title="巡检", brief="汇报结果", due=now.isoformat(),
                          repeat_every_s=60, repeat_until=(now if change == "extend" else later).isoformat())
    expire = ctx.duty.expire_event
    changes = {
        "reschedule": {"due": later.isoformat()},
        "pause": {"clear_due": True},
        "interval": {"repeat_every_s": 120},
        "extend": {"repeat_until": later.isoformat()},
        "note": {"last_note": "派送期间更新"},
    }
    updated = None

    async def expire_and_update(*args):
        nonlocal updated
        await expire(*args)
        updated = await schedule("task.update", tsk_id=task.id, status="running" if change in changes else change,
                                 **changes.get(change, {}))

    monkeypatch.setattr(ctx.duty, "expire_event", expire_and_update)
    await ctx.duty.expirations(now)
    assert len(ctx.store.events.list(kind="timer")) == 1
    assert updated is not None
    if change == "note":
        updated.due = now + timedelta(minutes=1)
    assert ctx.store.tasks.require(task.id) == updated
