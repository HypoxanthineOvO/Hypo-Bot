import asyncio

import pytest
from pydantic import ValidationError

from hypo_agent.config.runtime import Machine, ModelProfile
from hypo_agent.reports import read_report
from hypo_agent.runtime.tests.activity_support import activity_delivery
from hypo_agent.runtime.worker import ProposedAction, WorkerRunResult
from hypo_agent.schema import AgentError, Event, Place, Sender, Task, ToolInvocation, WorkerInjectArgs, new_id


def verified_owner_delivery(ctx, *, kind="director"):
    node, delivery = activity_delivery(ctx, kind=kind, owner=True)
    event_id = new_id("evt")
    event = Event(id=event_id, kind="message", dedup_key=f"console:{event_id}", channel_id="console",
                  bat_id=delivery.trace_id, occurred_at=ctx.now(), received_at=ctx.now(),
                  seen_from="owner", from_self=True, place=Place(id="owner", kind="direct", title="控制台"),
                  sender=Sender(account="console-owner", display_name="本人"))
    ctx.store.events.put(event)
    delivery.events = [event]
    delivery.reply_place = "console:owner"
    ctx.store.deliveries.put(delivery)
    return node, delivery


async def call(ctx, delivery, name, call_id, **arguments):
    return await ctx.tools.invoke(delivery.node_id, ToolInvocation(
        dlv_id=delivery.id, tool_call_id=call_id, name=name, arguments=arguments,
    ))


async def spawn(ctx, delivery, title, *, kind="pi_worker", **executor):
    result = await call(ctx, delivery, "worker.spawn", title, title=title, brief="核对原始问题",
                        executor={"kind": kind, **executor})
    return result["tsk_id"]


@pytest.fixture
async def worker_reports(ctx, monkeypatch):
    reports = []

    async def deliver(note):
        if note.facts.get("type") == "worker_report":
            reports.append(note)
        ctx.store.deliveries.put(note)
        return note

    monkeypatch.setattr(ctx.runtime, "deliver", deliver)
    ctx.config.current.gate.dry_run = True
    yield reports
    await ctx.worker_manager.stop()


@pytest.mark.parametrize("limit", [1, 2])
async def test_spawn_returns_while_workers_are_running(ctx, worker_reports, limit):
    _, delivery = activity_delivery(ctx, owner=True)
    ctx.config.current.executors.budget.max_concurrent = limit
    started = {title: asyncio.Event() for title in ("任务甲", "任务乙")}
    release = {title: asyncio.Event() for title in started}

    class Driver:
        async def run(self, *, prompt, **kwargs):
            title = next(title for title in started if title in prompt)
            started[title].set()
            await release[title].wait()
            return WorkerRunResult(status="done", summary=title, driver="pi_worker")

    ctx.worker_manager.pi = Driver()
    first, second = await asyncio.wait_for(asyncio.gather(
        spawn(ctx, delivery, "任务甲"), spawn(ctx, delivery, "任务乙"),
    ), timeout=2)
    assert first != second
    await asyncio.wait_for(started["任务甲"].wait(), timeout=2)
    if limit == 1:
        assert not started["任务乙"].is_set()
        release["任务甲"].set()
    await asyncio.wait_for(started["任务乙"].wait(), timeout=2)
    assert not any(note.facts["task_report"]["tsk_id"] == second for note in worker_reports)
    release["任务乙"].set()
    assert (await ctx.worker_manager.wait_task(second, timeout=2)).status == "done"
    if limit == 2:
        assert ctx.store.tasks.require(first).status == "running"
    release["任务甲"].set()
    assert (await ctx.worker_manager.wait_task(first, timeout=2)).status == "done"
    assert {note.facts["task_report"]["tsk_id"] for note in worker_reports} == {first, second}


@pytest.mark.parametrize("kind", ["pi_worker", "codex"])
async def test_inject_continues_same_task_and_reports_once(ctx, worker_reports, kind):
    _, delivery = verified_owner_delivery(ctx)
    _, followup = verified_owner_delivery(ctx)
    started = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]
    calls = []

    class Driver:
        async def run(self, **kwargs):
            index = len(calls)
            calls.append(kwargs)
            if index < len(release):
                started[index].set()
                await release[index].wait()
            return WorkerRunResult(status="done", summary=f"第 {index + 1} 轮结果",
                                   report_markdown=f"第 {index + 1} 轮完整报告", driver=kind,
                                   session_ref=f"session-{index + 1}", steps_used=1)

    if kind == "codex":
        ctx.config.current.executors.machines = [Machine(machine="test-codex", drivers=["codex"])]
        ctx.worker_manager.codex = Driver()
    else:
        ctx.worker_manager.pi = Driver()
    tsk_id = await spawn(ctx, delivery, "查资料", kind=kind)
    await asyncio.wait_for(started[0].wait(), timeout=2)

    fixture_value = "fixture-" + "redaction-value"
    message = f"  补查第四周，password={fixture_value}  "
    for _ in range(2):
        queued = await call(ctx, followup, "worker.inject", "add-week", tsk_id=tsk_id, message=message)
        assert queued == {"tsk_id": tsk_id, "queued": True, "status": "running"}
    await call(ctx, followup, "worker.inject", "add-appendix", tsk_id=tsk_id, message="核对附录")
    pending = ctx.worker_manager._meta_get(f"worker:followups:{tsk_id}")
    assert pending == {"messages": [
        {"text": "补查第四周，password=[已隐藏密钥]", "dlv_id": followup.id},
        {"text": "核对附录", "dlv_id": followup.id},
    ]}
    intent = ctx.worker_manager._meta_get(f"tool_intent:{followup.id}:add-week")
    assert "arguments" not in intent
    entries = ctx.store.journal.list(trace_id=followup.trace_id)
    assert all(fixture_value not in entry.model_dump_json() for entry in entries)
    assert any(entry.module == "C3" and entry.detail.get("tool_name") == "worker.inject" for entry in entries)

    release[0].set()
    await asyncio.wait_for(started[1].wait(), timeout=2)
    assert not worker_reports
    await call(ctx, followup, "worker.inject", "add-source", tsk_id=tsk_id, message="注明数据来源")
    release[1].set()
    task = await ctx.worker_manager.wait_task(tsk_id, timeout=2)

    assert len(calls) == 3
    assert "[主人补充]\n- 补查第四周，password=[已隐藏密钥]\n- 核对附录" in calls[1]["prompt"]
    assert "- 注明数据来源" in calls[2]["prompt"]
    if kind == "codex":
        assert [entry.get("resume_session_id") for entry in calls] == [None, "session-1", "session-2"]
    else:
        assert "第 1 轮完整报告" in calls[1]["prompt"]
    assert task.status == "done" and task.executor.ref == "session-3"
    assert len(worker_reports) == len(task.outputs) == 1
    note = worker_reports[0]
    assert note.origin_dlv_id == delivery.id
    assert note.facts["task_report"]["summary"] == "第 3 轮结果"
    report = read_report(ctx.store.path, task.outputs[0])
    assert report.tsk_id == tsk_id and report.markdown == "第 3 轮完整报告"
    assert ctx.worker_manager._meta_get(f"worker:followups:{tsk_id}") is None


async def test_inject_during_report_polish_reopens_worker_pass(ctx, worker_reports):
    _, delivery = verified_owner_delivery(ctx)
    ctx.config.current.executors.model_profiles["polish"] = ModelProfile(driver="codex", model="polisher")
    polishing = asyncio.Event()
    release = asyncio.Event()
    worker_prompts = []
    polish_prompts = []

    class Worker:
        async def run(self, *, prompt, **kwargs):
            worker_prompts.append(prompt)
            return WorkerRunResult(status="done", summary="核对完成", report_markdown="原始报告")

    class Polisher:
        async def run(self, *, prompt, **kwargs):
            polish_prompts.append(prompt)
            if len(polish_prompts) == 1:
                polishing.set()
                await release.wait()
            return WorkerRunResult(status="done", summary=f"整理结果 {len(polish_prompts)}", report_markdown="整理报告")

    ctx.worker_manager.pi, ctx.worker_manager.codex = Worker(), Polisher()
    tsk_id = await spawn(ctx, delivery, "查资料", report_profile="polish")
    await asyncio.wait_for(polishing.wait(), timeout=2)
    await call(ctx, delivery, "worker.inject", "while-polishing", tsk_id=tsk_id, message="补查下周")
    release.set()
    assert (await ctx.worker_manager.wait_task(tsk_id, timeout=2)).status == "done"
    assert len(worker_prompts) == len(polish_prompts) == 2
    assert "[主人补充]" in worker_prompts[1] and "补查下周" in polish_prompts[1]
    assert [note.facts["task_report"]["summary"] for note in worker_reports] == ["整理结果 2"]


async def test_waiting_owner_and_approved_execution_keep_followups(ctx, worker_reports):
    _, delivery = verified_owner_delivery(ctx)
    ctx.config.current.executors.redline_actions = ["office_write"]
    executing = asyncio.Event()
    release = asyncio.Event()
    calls = []

    class Driver:
        async def run(self, *, prompt, mode, **kwargs):
            calls.append((mode, prompt))
            if len(calls) == 1:
                return WorkerRunResult(status="needs_approval", summary="请示草稿修改", driver="pi_worker",
                                       proposed_action=ProposedAction("office_write", "拟改草稿"))
            if len(calls) == 2:
                executing.set()
                await release.wait()
            return WorkerRunResult(status="done", summary="报告已核对", driver="pi_worker")

    ctx.worker_manager.pi = Driver()
    tsk_id = await spawn(ctx, delivery, "核对并更新草稿")
    assert (await ctx.worker_manager.wait_task(tsk_id, timeout=2)).status == "waiting_owner"
    result = await call(ctx, delivery, "worker.inject", "while-waiting", tsk_id=tsk_id, message="先检查草稿版本")
    assert result["status"] == "waiting_owner"
    assert len(calls) == 1 and not worker_reports
    ask = ctx.store.asks.list(trace_id=delivery.trace_id)[0]
    await ctx.gate.answer(ask.id, "同意", None, "console")
    await asyncio.wait_for(executing.wait(), timeout=2)
    await call(ctx, delivery, "worker.inject", "while-approved", tsk_id=tsk_id, message="报告注明复核日期")
    release.set()
    assert (await ctx.worker_manager.wait_task(tsk_id, timeout=2)).status == "done"
    assert [mode for mode, _ in calls] == ["readonly", "office_write", "readonly"]
    assert "[主人补充]\n- 先检查草稿版本" in calls[1][1]
    assert "超出批准范围的操作仍需单独请示" in calls[1][1]
    assert "- 报告注明复核日期" in calls[2][1]
    assert len(worker_reports) == 1


@pytest.mark.parametrize("status", ["missing", "done", "failed", "timed_out", "waiting_other"])
async def test_inject_requires_active_task(ctx, status):
    node, delivery = verified_owner_delivery(ctx)
    tsk_id = new_id("tsk")
    if status != "missing":
        ctx.store.tasks.put(Task(id=tsk_id, trace_id=delivery.trace_id, owner_node=node.id,
                                 title="核对", brief="对照数据", status=status, updated_at=ctx.now()))
    if status == "waiting_other":
        assert await call(ctx, delivery, "worker.inject", "status", tsk_id=tsk_id, message="补充") == {
            "tsk_id": tsk_id, "queued": True, "status": "waiting_other",
        }
    else:
        with pytest.raises(AgentError, match="不存在或已结束") as error:
            await call(ctx, delivery, "worker.inject", "status", tsk_id=tsk_id, message="补充")
        assert error.value.error.code == "invalid_request"


async def test_inject_requires_owner_and_responsible_node(ctx):
    node, non_owner = activity_delivery(ctx, owner=False)
    _, other_node = verified_owner_delivery(ctx, kind="manager")
    task = Task(id=new_id("tsk"), trace_id=non_owner.trace_id, owner_node=node.id,
                title="核对", brief="对照数据", status="running", updated_at=ctx.now())
    ctx.store.tasks.put(task)
    for delivery in (non_owner, other_node):
        with pytest.raises(AgentError) as error:
            await call(ctx, delivery, "worker.inject", "scope", tsk_id=task.id, message="补充")
        assert error.value.error.code == "forbidden"


async def test_inject_rejects_owner_tags_without_owner_events(ctx):
    node, delivery = activity_delivery(ctx, owner=True)
    task = Task(id=new_id("tsk"), trace_id=delivery.trace_id, owner_node=node.id,
                title="核对", brief="对照数据", status="running", updated_at=ctx.now())
    ctx.store.tasks.put(task)

    assert delivery.tags.from_owner and not delivery.events
    with pytest.raises(AgentError) as error:
        await call(ctx, delivery, "worker.inject", "unverified-owner", tsk_id=task.id, message="补充")
    assert error.value.error.code == "forbidden"
    assert ctx.worker_manager._meta_get(f"worker:followups:{task.id}") is None


def test_inject_message_validation():
    assert WorkerInjectArgs(tsk_id="tsk_example", message="  更正 \n").message == "更正"
    with pytest.raises(ValidationError):
        WorkerInjectArgs(tsk_id="tsk_example", message=" \t\n")
