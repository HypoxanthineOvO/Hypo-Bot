from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from hypo_agent.config.models import IdleSchedulerConfig
from hypo_agent.proactive import idle_scheduler
from hypo_agent.proactive.state import State
from hypo_agent.runtime.context_inject import load_snapshot, prepare_context
from hypo_agent.schema import Error, Task, TaskReport, ToolInvocation, WorkerSpawnArgs, new_id


@pytest.fixture
def window(ctx, tmp_path, monkeypatch):
    clock = [datetime(2026, 11, 30, 4, tzinfo=timezone.utc)]
    monkeypatch.setattr(ctx, "now", lambda: clock[0])
    # Keep real queue entries pending until the test advances them.
    monkeypatch.setattr(ctx.runtime, "_worker", AsyncMock())
    (tmp_path / "idle-tasks.md").write_text("""## [x] 修复导出
- id: export
- repo_path: /work/project
- execution_mode: branch_worker

验证导出。后续长说明不放入事件。

## [ ] 已暂停
- id: paused

暂停的任务
""")
    config = IdleSchedulerConfig(
        director_owned=True, enabled=True, director_cooldown_minutes=30, tasks_file="idle-tasks.md",
        state_db_path=str(tmp_path / "idle.db"), works_origin="https://works.example.test",
        active_audit={"enabled": True}, dynamic_propose={"enabled": True},
        pool_policies={"work": {"any_time_min_remaining": 70, "model_spec": "codex_cpa/work"},
                       "low": {"any_time_min_remaining": 80}, "ask": {"any_time_min_remaining": 50, "propose_only": True}},
    )
    ctx.config.current.proactive.idle_scheduler = config
    ctx.config.current.proactive.pulse.enabled = False
    requests = []

    def handle(request):
        requests.append(request.url.path)
        return httpx.Response(200, json={"providers": [
            {"id": name, "status": "ok", "windows": [{"remainingPercent": remaining}]}
            for name, remaining in (("work", 90), ("low", 65), ("ask", 99))
        ]})

    async def probe(*args, **kwargs):
        return await idle_scheduler.run_idle_scheduler(*args, http_transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr("hypo_agent.proactive.cli.run_idle_scheduler", probe)
    forbidden = Mock(side_effect=AssertionError("不应启动旧执行器或通知"))
    for name in ("run_branch_worker", "run_classmate_audit", "run_active_audit", "invoke_model"):
        monkeypatch.setattr(idle_scheduler, name, forbidden)
    monkeypatch.setattr("hypo_agent.proactive.cli.OpsNotifier", forbidden)
    monkeypatch.setattr("hypo_agent.duty.core_sender", forbidden)
    yield config, clock, requests
    forbidden.assert_not_called()


async def tick(ctx):
    schedule, = [item for item in ctx.duty.schedule_items() if item.id == "builtin:idle_scheduler"]
    trigger = await ctx.inbox.internal("timer", new_id("evt"), {**schedule.payload, "to": schedule.to})
    await ctx.switchboard.run_one(ctx.store.batches.require(trigger.bat_id))
    await ctx.duty.proactive_jobs["idle_scheduler"]
    assert ctx.gate.meta_get("duty:slot:idle_scheduler")["consecutive_failures"] == 0
    return [event for event in ctx.store.events.list(kind="timer") if event.payload["type"] == "idle_window"]


async def test_idle_timer_reaches_director_and_tracks_spawn_by_trace(ctx, window, tmp_path):
    config, clock, requests = window
    state = State(config.state_db_path)
    for _ in range(3):
        state.record_idle_task_run("export", clock[0], "failed", "work", "旧失败")
    wake, = await tick(ctx)
    await ctx.switchboard.run_one(ctx.store.batches.require(wake.bat_id))
    delivery, = ctx.store.deliveries.list(trace_id=wake.bat_id)
    assert delivery.node_id == ctx.nodes.director().id and delivery.expect == "task"
    assert delivery.events[0].payload == {
        "type": "idle_window", "expect": "task", "to": "director",
        "quiet_hours": False, "tasks_file": str((tmp_path / "idle-tasks.md").resolve()),
        "pools": [{"pool_id": "work", "provider": "work", "model_spec": "codex_cpa/work",
                   "remaining_percent": 90, "hours_until_reset": None}],
        "tasks": [{"id": "export", "title": "修复导出", "repo_path": "/work/project", "goal": "验证导出",
                   "execution_mode": "branch_worker", "kind": "research", "cooldown_hours": 72,
                   "preferred_providers": []}],
    }
    delivery.status = "finished"
    ctx.store.deliveries.put(delivery)
    assert len(await tick(ctx)) == 1
    clock[0] += timedelta(minutes=30)
    args = WorkerSpawnArgs(title="验证导出", brief="核对测试", executor={"kind": "local_session"})
    spawned = await ctx.worker_manager.spawn(ctx.nodes.director(), delivery, args, new_id("tsk"))
    assert len(await tick(ctx)) == 1
    assert requests == ["/api/subscriptions"]
    task = ctx.store.tasks.require(spawned.tsk_id)
    task.status = "done"
    ctx.store.tasks.put(task)
    assert len(await tick(ctx)) == 2
    assert not ctx.store.sends.list()


@pytest.mark.parametrize("reason", ["low", "reserved", "coding", "dry_run"])
async def test_idle_window_skips(ctx, window, reason):
    config, clock, requests = window
    state = State(config.state_db_path)
    if reason == "low":
        config.pool_policies["work"].any_time_min_remaining = 95
    elif reason == "reserved":
        state.set_quota_lease("work", mode="reserved", until_at=clock[0] + timedelta(hours=1))
    elif reason == "coding":
        state.save_owner_state(dict(mode=reason, focus="", evidence=[]), updated_at=clock[0], watermark=clock[0])
    else:
        ctx.config.current.gate.dry_run = True
    assert await tick(ctx) == []
    assert ctx.gate.meta_get("duty:last_idle_wake") is None
    assert requests == ([] if reason == "coding" else ["/api/subscriptions"])


async def test_director_legacy_provider_map(ctx, window):
    config, _, _ = window
    config.pool_policies = {}
    config.provider_model_map = {"work": "codex_cpa/work"}
    wake, = await tick(ctx)
    assert [pool["pool_id"] for pool in wake.payload["pools"]] == ["work"]


async def test_probe_failure_is_recorded_without_cooldown(ctx, window, monkeypatch):
    async def unavailable(*args):
        raise httpx.ConnectError("offline")

    with monkeypatch.context() as patch:
        patch.setattr(idle_scheduler, "_works_payload", unavailable)
        trigger = await ctx.inbox.internal("timer", "offline", {"type": "idle_scheduler", "to": "core"})
        await ctx.duty.dispatch_proactive(trigger)
        await ctx.duty.proactive_jobs["idle_scheduler"]
    assert ctx.gate.meta_get("duty:slot:idle_scheduler")["last_error"]["code"] == "works_subscriptions_unavailable"
    assert ctx.gate.meta_get("duty:last_idle_wake") is None
    assert len(await tick(ctx)) == 1


def test_standalone_cli_does_not_start_workers(demo_config, capsys):
    from hypo_agent.proactive.cli import main

    (demo_config / "proactive.yaml").write_text("idle_scheduler:\n  director_owned: true\n  enabled: true\n")
    with pytest.raises(SystemExit):
        main(["idle-scheduler", "--config-dir", str(demo_config)])
    assert "director_owned" in capsys.readouterr().err


@pytest.mark.parametrize("night", [False, True])
async def test_quiet_hours_still_wake_without_open_transaction(ctx, window, monkeypatch, night):
    config, clock, _ = window
    if night:
        ctx.config.current.gate.night_autonomous.enabled = True
        clock[0] += timedelta(hours=12)
    else:
        config.propose_quiet_start_hour, config.propose_quiet_end_hour = 11, 13
    ctx.config.current.routing.stand_in.enabled = True
    State(config.state_db_path).save_owner_state(dict(mode="meeting", focus="", evidence=[]),
        updated_at=clock[0], watermark=clock[0], core_path=ctx.store.db_path)
    emit = ctx.duty.emit

    async def check_transaction(key, payload):
        assert ctx.store.depth == 0
        return await emit(key, payload)

    monkeypatch.setattr(ctx.duty, "emit", check_transaction)
    wake, = await tick(ctx)
    assert wake.payload["quiet_hours"] is True
    assert not ctx.store.sends.list()


async def test_coding_yields_only_shared_pools_and_includes_task_constraints(ctx, window, tmp_path):
    config, clock, _ = window
    config.pool_policies["low"].yield_when_owner_coding = False
    config.pool_policies["low"].any_time_min_remaining = 60
    config.provider_model_map = {"low": "zhipu/glm"}
    State(config.state_db_path).save_owner_state(dict(mode="coding", focus="", evidence=[]),
        updated_at=clock[0], watermark=clock[0], core_path=ctx.store.db_path)
    (tmp_path / "idle-tasks.md").write_text("""## [x] 核对导出
- id: verify
- kind: deep_dive
- cooldown_hours: 6
- preferred_providers: low, work
- required_pools: low

只看导出逻辑。

## [x] 待批准
- id: propose
- approval: propose

等待许可
""")
    wake, = await tick(ctx)
    assert wake.payload["pools"] == [{"pool_id": "low", "provider": "low", "model_spec": "zhipu/glm",
                                      "remaining_percent": 65, "hours_until_reset": None}]
    task, = wake.payload["tasks"]
    assert task == dict(id="verify", title="核对导出", repo_path=None, kind="deep_dive", cooldown_hours=6,
                        preferred_providers=["low", "work"], required_pools=["low"],
                        goal="只看导出逻辑", execution_mode="readonly")


async def idle_delivery(ctx):
    wake, = await tick(ctx)
    await ctx.switchboard.run_one(ctx.store.batches.require(wake.bat_id))
    delivery, = ctx.store.deliveries.list(trace_id=wake.bat_id)
    return wake, delivery


@pytest.mark.parametrize("status", ["queued", "submitted"])
async def test_inflight_idle_turn_blocks_next_wake(ctx, window, status):
    _, clock, requests = window
    _, delivery = await idle_delivery(ctx)
    clock[0] += timedelta(hours=1)
    delivery.status = status
    ctx.store.deliveries.put(delivery)
    assert len(await tick(ctx)) == 1
    assert requests == ["/api/subscriptions"]
    delivery.status = "finished"
    ctx.store.deliveries.put(delivery)
    assert len(await tick(ctx)) == 2


@pytest.mark.parametrize("fallback", [False, True])
async def test_idle_report_preserves_origin_and_can_archive(ctx, window, fallback):
    _, clock, requests = window
    wake, origin = await idle_delivery(ctx)
    node = ctx.nodes.director()
    args = WorkerSpawnArgs(title="闲时 export", brief="验证", executor={"kind": "local_session"})
    spawned = await ctx.worker_manager.spawn(node, origin, args, new_id("tsk"))
    task = ctx.store.tasks.require(spawned.tsk_id)
    task.status = "done"
    ctx.store.tasks.put(task)
    origin.status = "finished"
    if fallback:
        origin.events = []
    ctx.store.deliveries.put(origin)
    report = TaskReport(tsk_id=task.id, executor_ref="fixture", result="done", summary="验证通过")
    await ctx.worker_manager._deliver_note(task, origin.id, report, None)
    note = ctx.store.deliveries.require("dlv_worker_" + task.id)
    assert note.status == "queued" and note.facts["origin_evt_ids"] == [wake.id]
    clock[0] += timedelta(hours=1)
    assert len(await tick(ctx)) == 1
    assert requests == ["/api/subscriptions"]

    ctx.store.tasks.put(Task(id=new_id("tsk"), trace_id=new_id("bat"), owner_node=node.id,
                             title="其他在办事项", brief="核实", status="running", updated_at=ctx.now()))
    note.status = "submitted"
    ctx.store.deliveries.put(note)
    prepare_context(ctx, node, note, "idle-report")
    situation = load_snapshot(ctx.store, note.id)["delivery_facts"]["recent_situation"]
    assert situation["scope"] == "全部主任线"
    assert situation["active_tasks"][0]["title"] == "其他在办事项"
    result = await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=note.id, tool_call_id="save",
        name="archive.write", arguments={"kind": "object", "source_refs": note.facts["origin_evt_ids"],
            "data": {"type": "project", "title": task.title, "body": report.summary,
                     "temporal_kind": "status_snapshot"}}))
    saved = ctx.store.objects.require(result["id"])
    assert saved.source_refs == [wake.id] and saved.temporal_kind == "status_snapshot"


async def test_failed_idle_window_is_recorded_without_owner_notice(ctx, window, monkeypatch):
    _, delivery = await idle_delivery(ctx)
    notify = AsyncMock()
    monkeypatch.setattr(ctx.gate, "notify_owner", notify)
    await ctx.runtime._failed(delivery, Error(code="timeout", message="超时"))
    assert ctx.store.deliveries.require(delivery.id).status == "failed"
    notify.assert_not_awaited()


async def test_merged_worker_reports_use_each_tasks_own_event(ctx, window):
    wake, idle = await idle_delivery(ctx)
    other = await ctx.inbox.internal("timer", "other", {"type": "director_recap", "to": "director"})
    await ctx.switchboard.run_one(ctx.store.batches.require(other.bat_id))
    recap, = ctx.store.deliveries.list(trace_id=other.bat_id)
    node = ctx.nodes.director()
    notes = []
    for origin in (idle, recap):
        args = WorkerSpawnArgs(title=origin.events[0].payload["type"], brief="核对", executor={"kind": "local_session"})
        spawned = await ctx.worker_manager.spawn(node, origin, args, new_id("tsk"))
        task = ctx.store.tasks.require(spawned.tsk_id)
        task.status = "done"
        ctx.store.tasks.put(task)
        origin.status = "finished"
        ctx.store.deliveries.put(origin)
        report = TaskReport(tsk_id=task.id, executor_ref="fixture", result="done", summary="核对完成")
        await ctx.worker_manager._deliver_note(task, origin.id, report, None)
        notes.append(ctx.store.deliveries.require("dlv_worker_" + task.id))
    prepare_context(ctx, node, notes[0], "merged")
    reports = load_snapshot(ctx.store, notes[0].id)["delivery_facts"]["worker_reports"]
    assert {row["trace_id"]: row["origin_evt_ids"] for row in reports} == {
        wake.bat_id: [wake.id], other.bat_id: [other.id]}
