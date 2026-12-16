from unittest.mock import AsyncMock

import pytest

from hypo_agent.config.runtime import Machine
from hypo_agent.runtime.worker.commentary import bridge_worker_progress, noisy_progress
from hypo_agent.runtime.worker.drivers import _human_milestone
from hypo_agent.schema import Batch, Delivery, Executor, PlaceCard, Task, TaskReport, new_id
from hypo_agent.switchboard.state import empty_tags, load


@pytest.fixture
def worker_task(ctx, active_delivery):
    node, delivery = active_delivery
    task = Task(id=new_id("tsk"), trace_id=delivery.trace_id, owner_node=node.id, title="磁盘排查",
                brief="核对目录占用", executor=Executor(kind="pi_worker"), status="running", updated_at=ctx.now())
    ctx.store.tasks.put(task)
    return task


@pytest.mark.parametrize("note", [
    "", " 好了 ", "找到了日志\n正在核对时间", "已找到异常记录\n", "发现" * 81,
    "```text 日志记录```", "  {日志记录}  ", '报告含 "proposed_action" 字段', "后台仍在推进",
    "第 2 步：分析排查线索", " 第3步：执行检查 `df -h`", "已启动任务", "已建立会话",
    "正在由报告模型整理", "正在梳理检查材料", "正在执行命令", "开始执行已批准修复", "执行已批准修复",
    "Pi 正在执行检查", "ZCode 正在执行任务", "ACP 第 2 步", "ACP（报告模型）",
    "检查 `ls /var/log`", "核对 `git status --short`", "运行 `hypo-vault list`",
    "运行 `passbridge list`", "正在调用 PassBridge env",
    "已找到同事两条协作分支。我会用 hypo-exp 整理表述。",
    "正在阅读 SKILL.md 模板说明",
    "我先核对当前主机、只读限制和 Vault 注入入口", "沙箱禁止提权", "运行 df -h 查看容量",
    "检查 worker-host 当前空间", "检查 worker-alias 当前空间", "终端输出如下", "先调用 capability.call 确认配置",
])
async def test_worker_skips_noisy_progress_at_any_step(ctx, worker_task, note):
    ctx.config.current.executors.machines = [Machine(machine="worker-host", ssh_host="worker-alias")]
    assert noisy_progress(note, ctx)
    assert await bridge_worker_progress(ctx, worker_task, 8, note) is None
    assert not ctx.store.sends.list(trace_id=worker_task.trace_id)


@pytest.mark.parametrize("text", [
    " ", "已查明", "发现" * 71, '  {"summary": "检查完毕"}', " {未完成的报告",
    '结论如下\n```json\n{"summary": "检查完毕"}\n```', "发现这些内容 ```",
    "已启动排查会话", "第 1 步：分析排查线索", "ACP 正在处理任务", "Pi 正在读取技能", "ZCode 正在执行",
])
def test_codex_rejects_invalid_milestone(text):
    assert _human_milestone(text) is None


def test_codex_milestone_collapses_whitespace_and_redacts():
    placeholder = "fixture-" + "password" * 2
    assert _human_milestone(f"  找到配置项\n  password={placeholder}  ") == "找到配置项 password=[已隐藏密钥]"


async def test_worker_milestones_throttle_at_60_seconds_and_cap_at_two(ctx, worker_task):
    async def progress(step):
        return await bridge_worker_progress(ctx, worker_task, step, f"已定位到异常目录 {step}")

    first = await progress(4)
    assert first.status == "sent"
    send = ctx.store.sends.require(first.snd_id)
    assert send.target.place == "console:owner"
    assert send.content[0].text == "已定位到异常目录 4"
    ctx.clock_offset_s += 59
    assert "过短" in (await progress(5)).reason
    ctx.clock_offset_s += 1
    assert (await progress(6)).status == "sent"
    ctx.clock_offset_s += 60
    assert (await progress(7)).reason == "本轮后台播报已达上限，等待最终结果"
    state = load(ctx, f"commentary_state:{worker_task.trace_id}")
    assert state["sent_count"] == state["worker_sent_count"] == 2


async def test_worker_does_not_send_to_non_owner_origin(ctx, worker_task):
    delivery = Delivery(id=new_id("dlv"), trace_id=worker_task.trace_id, node_id=worker_task.owner_node,
                        events=[], expect="reply", reply_place="sim_qq:project-group")
    ctx.store.deliveries.put(delivery)
    result = await bridge_worker_progress(ctx, worker_task, 5, "已查到异常占用", origin_dlv_id=delivery.id)
    assert result is None and not ctx.store.sends.list(trace_id=worker_task.trace_id)


async def test_owner_group_worker_milestones_keep_their_text_and_stay_private(ctx, active_delivery, worker_task):
    _, delivery = active_delivery
    delivery.reply_place = "sim_qq:project-group"
    delivery.tags = empty_tags()
    delivery.tags.from_owner = True
    ctx.store.deliveries.put(delivery)

    async def progress(step, note):
        return await bridge_worker_progress(ctx, worker_task, step, note, origin_dlv_id=delivery.id)

    assert await progress(1, "沙箱禁止提权") is None
    assert (await progress(2, "已确认占用来自过期备份")).status == "sent"
    ctx.clock_offset_s += 89
    assert (await progress(3, "正在核对备份时间")).status == "suppressed"
    ctx.clock_offset_s += 1
    assert (await progress(4, "查到有三份备份")).status == "sent"
    ctx.clock_offset_s += 90
    assert (await progress(5, "已经整理出清单")).status == "suppressed"
    sends = ctx.store.sends.list(trace_id=worker_task.trace_id)
    assert all(send.target.place == "sim_wechat:owner-direct" for send in sends)
    assert [send.content[0].text for send in sends] == [
        "已确认占用来自过期备份", "查到有三份备份",
    ]


@pytest.mark.parametrize("phase", ["readonly", "approved"])
async def test_worker_emits_meaningful_stage_to_delivery_reply(ctx, worker_task, phase):
    note = "已确认占用来自过期备份"
    assert not noisy_progress(note)
    result = await bridge_worker_progress(ctx, worker_task, 1, f" {note} ", origin_dlv_id="dlv_missing", phase=phase)
    assert result.status == "sent"
    assert ctx.store.sends.require(result.snd_id).content[0].text == note


async def test_worker_skips_polish_even_with_a_meaningful_note(ctx, worker_task):
    assert await bridge_worker_progress(ctx, worker_task, 9, "已确认占用来自过期备份", phase="polish") is None
    assert not ctx.store.sends.list(trace_id=worker_task.trace_id)


@pytest.mark.parametrize("origin_kind,from_owner,use_batch", [
    ("group", True, False), ("group", True, True), ("group", False, False), ("direct", True, False),
])
async def test_worker_report_persists_private_routing_facts(
    ctx, active_delivery, worker_task, monkeypatch, origin_kind, from_owner, use_batch,
):
    _, origin = active_delivery
    async def finish(note):
        ctx.store.deliveries.put(note.model_copy(update={"status": "finished"}))

    consume = AsyncMock(side_effect=finish)
    monkeypatch.setattr(ctx.runtime, "_execute", consume)
    origin.status = "finished"
    origin.tags = empty_tags()
    origin.tags.from_owner = from_owner
    if origin_kind == "group":
        origin.reply_place = "sim_wechat:report-group"
        ctx.store.places.put(PlaceCard(place_key=origin.reply_place, title="测试群", kind="group"))
    if use_batch:
        ctx.store.batches.put(Batch(id=origin.trace_id, place_key=origin.reply_place, event_ids=[],
                                   opened_at=ctx.now(), status="routed", tags=origin.tags))
        origin.reply_place = origin.tags = None
    ctx.store.deliveries.put(origin)
    report = TaskReport(tsk_id=worker_task.id, executor_ref="test", result="done", summary="已核对")
    report_rel = "reports/check.md"

    await ctx.worker_manager._deliver_note(worker_task, origin.id, report, report_rel)
    await ctx.runtime.workers[worker_task.owner_node]

    note = ctx.store.deliveries.require(f"dlv_worker_{worker_task.id}")
    assert note.reply_place == origin.reply_place
    assert note.origin_dlv_id == origin.id
    facts = {"type": "worker_report", "tsk_id": worker_task.id, "task_report": report.model_dump(mode="json"),
             "report_rel_path": report_rel}
    if origin_kind == "group" and from_owner:
        facts.update(origin_from_owner=True, origin_is_group=True, owner_private_place="sim_wechat:owner-direct")
    assert note.facts == facts
    assert note.status == "finished"
    consume.assert_awaited_once_with(note.model_copy(update={"status": "queued"}))


@pytest.mark.parametrize("pending", [False, True])
async def test_proposal_waits_only_with_a_real_task_ask(ctx, active_delivery, worker_task, monkeypatch, pending):
    from hypo_agent import reports
    from hypo_agent.schema import AskContext, AskOwnerArgs, TaskBlock
    from hypo_agent.runtime.worker.drivers import parse_worker_output

    node, origin = active_delivery
    if pending:
        ask = await ctx.gate.new_ask(origin.trace_id, node.id, AskOwnerArgs(
            question="调整目录吗？", options=["同意", "拒绝"],
            context=AskContext(who="", where="test", quote="", guess="")),
            TaskBlock(tsk_id=worker_task.id, action_kind="data_write"), notify=False)
    monkeypatch.setattr(ctx.runtime, "deliver", AsyncMock())
    result = parse_worker_output('{"summary":"建议调整目录","report_markdown":"调整方案",'
                                 '"proposed_action":{"action_kind":"data_write","subject":"更新目录"}}',
                                 machine_name="test", driver="codex", model="test")
    await ctx.worker_manager._finalize_task(task_id=worker_task.id, delivery_id=origin.id,
        machine=Machine(machine="test"), result=result, from_owner=False)
    task = ctx.store.tasks.require(worker_task.id)
    report, = reports.list_reports(ctx.store.path)
    note = ctx.runtime.deliver.await_args.args[0].facts["task_report"]
    assert "未执行" in task.last_note == report.summary == note["summary"]
    if pending:
        assert task.status == report.status == "waiting_owner"
        assert report.ask_id == ask.id and note["result"] == "question"
    else:
        assert task.status == report.status == note["result"] == "failed"
        assert not ctx.store.asks.list(status="open")


@pytest.mark.parametrize("phase", ["readonly", "approved"])
async def test_progress_send_exception_is_recorded_on_task(ctx, active_delivery, worker_task, monkeypatch, phase):
    _, origin = active_delivery
    monkeypatch.setattr(ctx.gate, "submit", AsyncMock(side_effect=RuntimeError("发送异常")))
    await ctx.worker_manager._progress(worker_task.id, origin.id, 2, "已查到有三份备份", phase=phase)
    entry, = [e for e in ctx.store.journal.list(trace_id=worker_task.trace_id)
              if e.outcome == "failed" and e.refs.tsk_id == worker_task.id]
    assert entry.detail == {"phase": phase, "step": 2, "error": "RuntimeError", "message": "发送异常"}
    assert ctx.store.tasks.require(worker_task.id).status == "running"


@pytest.mark.parametrize("driver", ["codex", "pi_worker"])
def test_explicit_driver_failure_takes_precedence_over_proposal(driver):
    from hypo_agent.runtime.worker.drivers import parse_worker_output

    result = parse_worker_output('{"result":"failed","summary":"写入失败","proposed_action":{"subject":"重试"}}',
                                 machine_name="test", driver=driver, model="test")
    assert result.status == "failed"


@pytest.mark.parametrize("close", [False, True])
async def test_historical_approved_worker_rechecks_close_before_reporting(ctx, active_delivery, worker_task,
                                                                          monkeypatch, close):
    import asyncio
    from hypo_agent.runtime.worker.models import WorkerRunResult
    from hypo_agent.schema import AskContext, AskOwnerArgs, TaskBlock

    node, origin = active_delivery
    manager = ctx.worker_manager
    worker_task.executor = Executor(kind="codex", machine="test")
    ctx.config.current.executors.machines = [Machine(machine="test", drivers=["codex"])]
    worker_task.status = "waiting_owner"
    ctx.store.tasks.put(worker_task)
    proposal = dict(ask_id=new_id("ask"), action_kind="data_write", target_machine="test",
                    origin_dlv_id=origin.id, subject="更新目录", after="增加页码")
    manager._meta_put("worker:meta:" + worker_task.id, {"origin_dlv_id": origin.id})
    manager._meta_put("worker:proposal:" + worker_task.id, proposal)
    manager._meta_put("worker:approval:" + proposal["ask_id"], manager._approval_binding(worker_task, proposal))
    await ctx.gate.new_ask(origin.trace_id, node.id, AskOwnerArgs(
        question="更新目录吗？", options=["同意", "拒绝"], change=manager._proposal_change(worker_task, proposal),
        context=AskContext(who="", where="test", quote="", guess="")),
        TaskBlock(tsk_id=worker_task.id, action_kind="data_write"), ask_id=proposal["ask_id"], notify=False)
    started = asyncio.Event()

    async def run(**kwargs):
        started.set()
        if close:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return WorkerRunResult(status="done", summary="迟到结果", report_markdown="未送达")
        return WorkerRunResult(status="needs_approval", summary="建议调整", report_markdown="新方案")

    monkeypatch.setattr(manager.codex, "run", run)
    monkeypatch.setattr(ctx.runtime, "deliver", AsyncMock())
    await ctx.gate.answer(proposal["ask_id"], "同意", None, "console")
    await asyncio.wait_for(started.wait(), 2)
    if close:
        manager.update_task(ctx.store.tasks.require(worker_task.id), "failed", "已撤回", ["保留"], origin.trace_id)
    task = await manager.wait_task(worker_task.id, timeout=2)
    assert task.status == "failed"
    notes = [call.args[0] for call in ctx.runtime.deliver.await_args_list
             if (call.args[0].facts or {}).get("type") == "worker_report"]
    if close:
        assert task.last_note == "已撤回" and task.outputs == ["保留"] and not notes
    else:
        assert "未执行" in task.last_note and notes[0].facts["task_report"]["result"] == "failed"
