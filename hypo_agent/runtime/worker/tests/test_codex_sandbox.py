import json

import pytest

from hypo_agent.config.runtime import Machine
from hypo_agent.runtime.worker.drivers import CodexDriver, parse_worker_output
from hypo_agent.runtime.worker.manager import WorkerManager
from hypo_agent.schema import (
    AgentError, Answer, Event, Executor, Place, Sender, Task, TaskBlock, WorkerInjectArgs, WorkerSpawnArgs, new_id,
)
from hypo_agent.switchboard.state import initial_tags


@pytest.mark.parametrize("action_kind", ["config_change", "data_write", "office_write", "other"])
async def test_codex_auto_propose_fix_executes_in_workspace_sandbox(ctx, active_delivery, action_kind):
    node, delivery = active_delivery
    event = Event(id=new_id("evt"), kind="message", dedup_key="console:owner:auto-fix", bat_id=delivery.trace_id,
                  channel_id="console", place=Place(id="owner", kind="direct", title="控制台"),
                  sender=Sender(account="console-owner", display_name="本人"),
                  occurred_at=ctx.now(), received_at=ctx.now())
    delivery.events, delivery.tags = [event], initial_tags(ctx, event)
    ctx.store.deliveries.put(delivery)
    ctx.config.current.executors.machines = [Machine(machine="test-device", drivers=["codex"])]
    calls = []

    class StubCodex(CodexDriver):
        async def run(self, *, prompt, machine, profile, budget, cwd, sandbox, **kwargs):
            calls.append(self.build_argv(machine=machine, profile=profile, cwd=cwd, sandbox=sandbox))
            action = {"action_kind": action_kind, "subject": "支付模块文档",
                      "command_or_plan": "更新支付模块 README 的目录链接"}
            return parse_worker_output(json.dumps({"summary": "核验结果",
                "proposed_action": action if len(calls) == 1 else None}),
                machine_name=machine.machine, driver="codex", model=profile.model)

    manager = WorkerManager(ctx, codex_driver=StubCodex(binary="codex"))
    task_id = new_id("tsk")
    await manager.spawn(node, delivery, WorkerSpawnArgs(title="修正文档", brief="更新目录链接",
        executor=Executor(kind="codex", mode="propose_fix")), task_id)
    assert (await manager.wait_task(task_id, timeout=5)).status == "done"
    assert not ctx.store.asks.list(trace_id=delivery.trace_id)
    planning, execution = calls
    planning_sandbox = planning.index("-s")
    execution_sandbox = execution.index("-s")
    assert planning[planning_sandbox:planning_sandbox + 2] == ["-s", "read-only"]
    assert execution[execution_sandbox:execution_sandbox + 2] == ["-s", "workspace-write"]
    assert "--dangerously-bypass-approvals-and-sandbox" not in execution


@pytest.mark.parametrize(("action_kind", "answer"), [
    ("delete_data", "拒绝"), ("auth_secret_change", "拒绝"), ("core_code_deploy", "同意"),
    ("service_restart", "拒绝"), ("spend_money", "拒绝"), ("external_secret_transfer", "拒绝"),
])
async def test_codex_readonly_then_requires_bound_gate_approval(ctx, active_delivery, action_kind, answer):
    node, delivery = active_delivery
    ctx.config.current.executors.machines = [Machine(machine="test-device", scope="public_service", drivers=["codex"])]
    ctx.config.current.executors.redline_actions = []  # The built-in redlines hold without configuration.
    calls = []

    class StubCodex(CodexDriver):
        async def run(self, *, prompt, machine, profile, budget, cwd, sandbox, **kwargs):
            calls.append((self.build_argv(machine=machine, profile=profile, cwd=cwd, sandbox=sandbox), prompt))
            proposed_action = {"action_kind": action_kind, "subject": "测试红线操作",
                               "after": "测试预期", "command_or_plan": "测试操作范围"}
            return parse_worker_output(json.dumps({"summary": "核验结果",
                "proposed_action": proposed_action if len(calls) == 1 else None}),
                machine_name=machine.machine, driver="codex", model=profile.model)

    manager = WorkerManager(ctx, codex_driver=StubCodex(binary="codex"))
    ctx.worker_manager = manager
    ctx.ask_hooks.append(manager.on_ask_answered)
    task_id = new_id("tsk")
    await manager.spawn(node, delivery, WorkerSpawnArgs(title="核查脚本", brief="只做只读排查",
        executor=Executor(kind="codex")), task_id)

    task = await manager.wait_task(task_id, timeout=5)
    assert task.executor.mode == "readonly" and task.status == "waiting_owner"
    (argv, prompt), = calls
    assert "--dangerously-bypass-approvals-and-sandbox" not in argv and argv[argv.index("-s") + 1] == "read-only"
    assert all(rule in prompt for rule in ("只能执行只读检查", "严禁修改配置", "严禁重启服务", "严禁写入业务数据",
                                          "ask.owner", action_kind))
    ask, = ctx.store.asks.list(trace_id=task.trace_id)
    assert ask.status == "open" and isinstance(ask.blocks, TaskBlock) and ask.blocks.tsk_id == task_id
    proposal = manager._meta_get("worker:proposal:" + task_id)
    assert proposal["ask_id"] == ask.id and proposal["action_kind"] == action_kind
    assert ask.change.after == "测试预期\n测试操作范围"
    await ctx.gate.answer(ask.id, answer, None, "console")
    if answer == "同意":
        assert (await manager.wait_task(task_id, timeout=5)).status == "done"
        approved_argv, approved_prompt = calls[1]
        assert "--dangerously-bypass-approvals-and-sandbox" in approved_argv and "-s" not in approved_argv
        assert "主人已明确批准下方这项具体操作" in approved_prompt
    assert len(calls) == (2 if answer == "同意" else 1)


@pytest.mark.parametrize(("scope", "mode", "bypass"), [
    ("public_service", "readonly", True), ("personal_only", "readonly", True),
    ("public_service", "propose_fix", False), ("personal_only", "propose_fix", False),
    ("personal_only", "execute_approved", False),
])
@pytest.mark.parametrize("verified", [True, False])
async def test_codex_sandbox_requires_both_owner_tag_and_verified_origin(
    ctx, active_delivery, scope, mode, bypass, verified,
):
    node, delivery = active_delivery
    event = Event(id=new_id("evt"), kind="message", dedup_key="console:owner:worker-test",
                  channel_id="console", place=Place(id="owner", kind="direct", title="控制台"),
                  sender=Sender(account="console-owner", display_name="本人"), bat_id=delivery.trace_id,
                  occurred_at=ctx.now(), received_at=ctx.now())
    delivery.events, delivery.tags = [event], initial_tags(ctx, event)
    if not verified:
        delivery.events = []  # Owner tags alone do not establish provenance.
    ctx.store.deliveries.put(delivery)
    ctx.config.current.executors.machines = [
        Machine(machine="test-device", scope=scope, drivers=["codex"]),
        Machine(machine="private-desktop", transport="ssh", ssh_host="ExampleDesktop"),
        Machine(machine="mac-mini", transport="ssh", ssh_host="ExampleLaptop"),
    ]
    calls = []

    class StubCodex(CodexDriver):
        async def run(self, *, prompt, machine, profile, budget, cwd, sandbox, **kwargs):
            calls.append((self.build_argv(machine=machine, profile=profile, cwd=cwd, sandbox=sandbox), prompt))
            return parse_worker_output('{"summary": "核验完成"}', machine_name=machine.machine,
                                       driver="codex", model=profile.model)

    manager = WorkerManager(ctx, codex_driver=StubCodex(binary="codex"))
    task_id = new_id("tsk")
    await manager.spawn(node, delivery, WorkerSpawnArgs(title="核查脚本", brief="只读核查",
        executor=Executor(kind="codex", mode=mode)), task_id)
    task = await manager.wait_task(task_id, timeout=5)
    (argv, prompt), = calls
    assert task.status == "done" and task.executor.mode == ("propose_fix" if mode == "propose_fix" else "readonly")
    bypass = bypass and verified
    assert ("--dangerously-bypass-approvals-and-sandbox" in argv) is bypass
    assert ("-s" in argv) is not bypass
    assert "主人已明确批准下方这项具体操作" not in prompt
    assert '机器 ID → ssh_host）：{"private-desktop": "ExampleDesktop", "mac-mini": "ExampleLaptop"}' in prompt
    assert "区分大小写" in prompt
    if bypass:
        assert all(rule in prompt for rule in ("SSH 检查", "读取本机文件", "安全可逆", "删除数据", "核心仓库代码",
            "生产配置", "重启服务", "鉴权或凭据", "花钱", "向外发送秘密", "ask.owner"))
    else:
        assert argv[argv.index("-s") + 1] == "read-only" and "只能执行只读检查" in prompt


@pytest.mark.parametrize(("action_kind", "approval_state"), [
    ("delete_data", "missing"), ("auth_secret_change", "open"),
    ("core_code_deploy", "rejected"), ("core_code_deploy", "wrong_task"),
    ("core_code_deploy", "changed_plan"), ("core_code_deploy", "changed_action"),
])
async def test_redline_entrypoint_rejects_unbound_or_modified_approval(ctx, active_delivery, action_kind, approval_state):
    node, delivery = active_delivery
    ctx.config.current.executors.machines = [Machine(machine="test-device", scope="public_service", drivers=["codex"])]
    calls = []

    class StubCodex(CodexDriver):
        async def run(self, **kwargs):
            calls.append(kwargs)
            return parse_worker_output(json.dumps({"summary": "需要批准",
                "proposed_action": {"action_kind": action_kind, "subject": "测试红线操作",
                                    "command_or_plan": "已提交的计划"}}),
                machine_name="test-device", driver="codex", model="fixture")

    manager = WorkerManager(ctx, codex_driver=StubCodex(binary="codex"))
    task_id = new_id("tsk")
    await manager.spawn(node, delivery, WorkerSpawnArgs(title="测试", brief="只读核查",
        executor=Executor(kind="codex")), task_id)
    assert (await manager.wait_task(task_id, timeout=5)).status == "waiting_owner"
    ask, = ctx.store.asks.list(trace_id=delivery.trace_id)
    proposal = manager._meta_get("worker:proposal:" + task_id)
    if approval_state in ("rejected", "wrong_task", "changed_plan", "changed_action"):
        ask.status = "answered"
        ask.answer = Answer(choice="拒绝" if approval_state == "rejected" else "同意", via="console")
        if approval_state == "wrong_task":
            ask.blocks.tsk_id = new_id("tsk")
        if approval_state == "changed_plan":
            proposal["command_or_plan"] = "换成另一项操作"
            manager._meta_put("worker:proposal:" + task_id, proposal)
        if approval_state == "changed_action":
            proposal["action_kind"] = "delete_data"
            manager._meta_put("worker:proposal:" + task_id, proposal)
        ctx.store.asks.put(ask)
    await manager._execute_approved_action(task_id=task_id,
        ask_id=None if approval_state == "missing" else ask.id, proposal=proposal)
    assert len(calls) == 1
    assert ctx.store.tasks.require(task_id).status == "failed"


async def test_worker_inject_rejects_mixed_delivery_and_rechecks_queued_provenance(ctx, active_delivery):
    node, delivery = active_delivery
    owner = Event(id=new_id("evt"), kind="message", dedup_key="console:owner:inject-test",
                  channel_id="console", place=Place(id="owner", kind="direct", title="控制台"),
                  sender=Sender(account="console-owner", display_name="本人"), bat_id=delivery.trace_id,
                  occurred_at=ctx.now(), received_at=ctx.now())
    stranger = owner.model_copy(update={"id": new_id("evt"), "channel_id": "sim_qq",
                                        "sender": Sender(account="unknown-test", display_name="陌生人")})
    delivery.events, delivery.tags = [owner, stranger], initial_tags(ctx, owner)
    ctx.store.deliveries.put(delivery)
    task = Task(id=new_id("tsk"), trace_id=delivery.trace_id, owner_node=node.id, title="核验补充",
                brief="只读核验", status="running", updated_at=ctx.now())
    ctx.store.tasks.put(task)
    manager = WorkerManager(ctx)
    args = WorkerInjectArgs(tsk_id=task.id, message="补查本周")
    key = f"worker:followups:{task.id}"
    with pytest.raises(AgentError) as error:
        await manager.inject(node, delivery, args)
    assert error.value.error.code == "forbidden" and manager._meta_get(key) is None

    delivery.events = [owner]
    ctx.store.deliveries.put(delivery)
    assert (await manager.inject(node, delivery, args)).queued
    item = {"text": args.message, "dlv_id": delivery.id}
    assert manager._meta_get(key) == {"messages": [item]}
    assert manager._take_followups(task.id) == [args.message]

    manager._meta_put(key, {"messages": ["来源不可核实的旧补充", item]})
    delivery.events = [owner, stranger]
    ctx.store.deliveries.put(delivery)
    assert manager._take_followups(task.id) == [] and manager._meta_get(key) is None
    assert sum(entry.outcome == "blocked" and entry.detail.get("phase") == "owner_followup"
               for entry in ctx.store.journal.list(trace_id=task.trace_id)) == 2
