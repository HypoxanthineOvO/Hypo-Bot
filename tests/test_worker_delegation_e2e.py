"""后台执行委派 + 按天报告 + 三大红线请示闭环 + 控制台读取 端到端测试。"""
import asyncio
import json
import sys
from pathlib import Path

import pytest

from hypo_agent import reports
from hypo_agent.config.runtime import Machine, WorkerBudget
from hypo_agent.runtime.worker import (
    AgyAcpDriver,
    CodexDriver,
    ProposedAction,
    WorkerManager,
    WorkerRunResult,
    resolve_machine,
    resolve_profile,
)
from hypo_agent.schema import (
    AgentError,
    Delivery,
    Executor,
    Matter,
    PersonTag,
    Route,
    Tags,
    TaskBlock,
    WorkerSpawnArgs,
)


def _tags(*, from_owner: bool) -> Tags:
    return Tags(
        person=PersonTag(person_id="ps_owner" if from_owner else "ps_junior", known=True, level=4 if from_owner else 1),
        from_owner=from_owner,
        to_assistant=True,
        matter=Matter(category="ops", about_owner=0.9, needs_action=0.9, urgent=0.8),
        owner_node=[],
        route=Route(action="director", node_id="nd_director", reason="ops"),
    )


def test_machine_scope_and_model_routing_policy(ctx):
    cfg = ctx.config.current.executors
    cfg.redline_actions = ["delete_data", "auth_secret_change", "core_code_deploy", "service_restart"]
    cfg.machines = [
        Machine(machine="shared-host", scope="public_service", transport="local", drivers=["codex", "agy_acp"]),
        Machine(machine="personal-host", scope="personal_only", transport="local", drivers=["codex", "agy_acp"]),
        Machine(machine="lab-host", scope="public_service", transport="ssh", ssh_host="dev-box", drivers=["codex"]),
    ]

    # 自动选机优先公共机器。显式选机只解析登记信息，动作授权另行判断。
    cfg.machines.reverse()
    assert resolve_machine(cfg, Executor(kind="codex"), from_owner=False).machine == "shared-host"
    assert resolve_machine(cfg, Executor(kind="codex"), from_owner=True).machine == "personal-host"
    assert resolve_machine(cfg, Executor(kind="codex", machine="personal-host"), from_owner=False).machine == "personal-host"
    pub = resolve_machine(cfg, Executor(kind="codex", machine="shared-host"), from_owner=False)
    assert pub.machine == "shared-host"
    with pytest.raises(AgentError) as exc:
        resolve_machine(cfg, Executor(kind="codex", machine="unknown"), from_owner=False)
    assert exc.value.error.code == "not_found"
    remote = resolve_machine(cfg, Executor(kind="codex", machine="lab-host"), from_owner=False)
    with pytest.raises(AgentError) as exc:
        resolve_profile(cfg, Executor(kind="agy_acp", profile="agy_neon"), remote)
    assert exc.value.error.code == "forbidden"

    # 本人可以显式选中已登记的私人机
    priv = resolve_machine(cfg, Executor(kind="codex", machine="personal-host"), from_owner=True)
    assert priv.machine == "personal-host"

    # 模型分档与紧急超快模式自动升档
    p_sol = resolve_profile(cfg, Executor(kind="codex", profile="codex_sol"), pub)
    assert p_sol is cfg.model_profiles["codex_sol"] and p_sol.service_tier == "default"

    p_urgent = resolve_profile(cfg, Executor(kind="codex", profile="codex_sol", urgent=True), pub)
    assert p_urgent is cfg.model_profiles["codex_sol_ultrafast"] and p_urgent.service_tier == "fast"

    p_terra = resolve_profile(cfg, Executor(kind="codex", profile="codex_terra"), pub)
    assert p_terra is cfg.model_profiles["codex_terra"]

    p_astra = resolve_profile(cfg, Executor(kind="codex", profile="codex_astra"), pub)
    assert p_astra is cfg.model_profiles["codex_astra"]

    p_neon = resolve_profile(cfg, Executor(kind="agy_acp", profile="agy_neon"), pub)
    assert p_neon is cfg.model_profiles["agy_neon"] and p_neon.driver == "agy_acp"


@pytest.mark.asyncio
async def test_codex_and_agy_acp_drivers_stream_real_subprocesses(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.delenv("HYPO_VAULT_HARNESS", raising=False)
    # 1. 模拟 Codex JSONL 流式输出子进程，验证实时进度、完整执行权限与结构化提取
    fake_codex = tmp_path / "fake_codex.py"
    fake_codex.write_text(
        """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
assert os.environ["XDG_RUNTIME_DIR"] == str(Path(__file__).parent)
assert os.environ["HYPO_VAULT_HARNESS"] == "hypo-agent-worker"
_ = sys.stdin.read()
assert "--json" in sys.argv and "--dangerously-bypass-approvals-and-sandbox" in sys.argv
assert "-s" not in sys.argv and "--sandbox" not in sys.argv
print(json.dumps({"type": "thread.started", "thread_id": "thr_test_001"}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": "systemctl --user status example-api.service"}}), flush=True)
payload = {
    "summary": "示例 API 节点 3 触发 429 限流导致学弟请求失败，建议切换备用池后重启代理。",
    "report_markdown": "# 示例 API 故障排查报告\\n\\n- 状态：example-api.service 存活但上游 429\\n",
    "proposed_action": {
        "action_kind": "service_restart",
        "subject": "重启 example-api.service 刷新连接池",
        "before": "当前上游池持续 429",
        "after": "执行 systemctl --user restart example-api.service"
    }
}
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "```json\\n" + json.dumps(payload, ensure_ascii=False) + "\\n```"}}), flush=True)
""",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)

    progress_seen = []
    codex = CodexDriver(binary=str(fake_codex))
    machine = Machine(machine="shared-host", scope="public_service", transport="local", workspace=str(tmp_path))
    from hypo_agent.config.runtime import default_model_profiles
    profiles = default_model_profiles()
    res = await codex.run(
        prompt="check cpa",
        machine=machine,
        profile=profiles["codex_sol"],
        budget=WorkerBudget(max_steps=5, timeout_s=15),
        cwd=str(tmp_path),
        on_progress=lambda step, note: progress_seen.append((step, note)),
    )
    assert res.status == "needs_approval"
    assert res.session_ref == "thr_test_001"
    assert res.steps_used == 1
    assert res.proposed_action is not None and res.proposed_action.action_kind == "service_restart"
    assert len(progress_seen) >= 2

    # 2. 模拟反重力 AGY ACP（JSON-RPC 2.0 stdio）子进程
    fake_agy = tmp_path / "fake_agy.py"
    fake_agy.write_text(
        """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
assert os.environ["XDG_RUNTIME_DIR"] == str(Path(__file__).parent)
assert os.environ["HYPO_VAULT_HARNESS"] == "fixture-custom-harness"
for line in sys.stdin:
    msg = json.loads(line)
    mid, method = msg.get("id"), msg.get("method")
    if method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}}), flush=True)
    elif method == "session/new":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "acp_sess_42"}}), flush=True)
    elif method in ("session/set_model", "session/set_config_option"):
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {}}), flush=True)
    elif method == "session/prompt":
        out = json.dumps({"summary": "人话简报：CPA 上游限流，建议批准重启。", "report_markdown": "# 清晰版 CPA 排查报告\\n\\n已梳理完成。"}, ensure_ascii=False)
        print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "acp_sess_42", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "```json\\n" + out + "\\n```"}}}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}}), flush=True)
        break
""",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)
    monkeypatch.setenv("HYPO_VAULT_HARNESS", "fixture-custom-harness")
    agy = AgyAcpDriver(binary=str(fake_agy))
    polished = await agy.run(
        prompt="polish report",
        machine=machine,
        profile=profiles["agy_neon"],
        budget=WorkerBudget(max_steps=5, timeout_s=15),
        cwd=str(tmp_path),
    )
    assert polished.status == "done"
    assert polished.session_ref == "acp_sess_42"
    assert "人话简报" in polished.summary
    assert "清晰版 CPA 排查报告" in polished.report_markdown


@pytest.mark.asyncio
async def test_cpa_troubleshooting_report_and_redline_ask_approval_loop(ctx):
    ctx.config.current.executors.redline_actions = [
        "delete_data", "auth_secret_change", "core_code_deploy", "service_restart",
    ]
    ctx.config.current.executors.machines = [
        Machine(machine="shared-host", scope="public_service", transport="local", drivers=["codex", "agy_acp"]),
    ]
    ctx.config.current.executors.budget = WorkerBudget(max_steps=10, timeout_s=30, max_concurrent=2, cooldown_s=0)

    class StubCodex:
        async def run(self, *, prompt, machine, profile, budget, cwd, sandbox="danger-full-access", on_progress=None, **_):
            assert sandbox == "danger-full-access" and "重启线上核心公共服务" in prompt
            if on_progress:
                await on_progress(1, "已检查 example-api.service 状态与最近日志")
            return WorkerRunResult(
                status="needs_approval",
                summary="原始取证：example-api 上游返回 429。",
                report_markdown="# Raw Codex Evidence\n\n429 on upstream pool.",
                session_ref="thr_cpa_01",
                steps_used=1,
                driver="codex",
                model=profile.model,
                proposed_action=ProposedAction(
                    action_kind="service_restart",
                    subject="重启 example-api.service",
                    before="服务运行中但上游连接池处于 429 冷却态",
                    after="批准后重启服务以刷新上游节点池",
                    command_or_plan="systemctl --user restart example-api.service",
                    target_machine="shared-host",
                ),
            )

    class StubAgy:
        async def run(self, *, prompt, machine, profile, budget, cwd, on_progress=None, **_):
            return WorkerRunResult(
                status="done",
                summary="学弟反馈的 CPA 报错是因为上游额度池触发 429，建议批准重启刷新节点。",
                report_markdown="# CPA 报错排查与修复建议\n\n## 现象\n学弟请求返回 429。\n\n## 建议\n等待主人批准后重启。",
                session_ref="acp_neon_01",
                steps_used=1,
                driver="agy_acp",
                model=profile.model,
            )

    approved_calls = []

    async def on_approved(task, proposal):
        approved_calls.append((task.id, proposal["action_kind"]))
        return "已通过审批测试钩子（未动真实线上服务）"

    manager = WorkerManager(ctx, codex_driver=StubCodex(), agy_driver=StubAgy(), approved_hook=on_approved)
    ctx.worker_manager = manager
    ctx.ask_hooks.append(manager.on_ask_answered)

    node = ctx.nodes.director()
    delivery = Delivery(
        id="dlv_cpa_junior_1",
        trace_id="bat_cpa_1",
        node_id=node.id,
        events=[],
        tags=_tags(from_owner=False),
        expect="reply",
    )
    ctx.store.deliveries.put(delivery)

    spawn_res = await manager.spawn(
        node,
        delivery,
        WorkerSpawnArgs(
            title="学弟 CPA 报错排查",
            brief="学弟说调用 CPA 报 429 错误，请只读检查本机 CPA 服务日志并给出排查报告。",
            executor=Executor(
                kind="pipeline",
                machine="shared-host",
                profile="codex_sol",
                report_profile="agy_neon",
            ),
            inputs=["service: example-api.service"],
        ),
        "tsk_cpa_001",
    )
    assert spawn_res.tsk_id == "tsk_cpa_001"

    task = await manager.wait_task("tsk_cpa_001", timeout=5)
    assert task.status == "waiting_owner"
    assert len(task.outputs) == 1
    rel_path = task.outputs[0]

    # 1. 验证按天目录 YYYY/MM/DD/xxx.md 已落盘并可读
    listed = reports.list_reports(ctx.store.path)
    assert any(r.rel_path == rel_path and r.report_model == "gemini-4-neon-high" and r.status == "waiting_owner" for r in listed)
    detail = reports.read_report(ctx.store.path, rel_path)
    assert "CPA 报错排查与修复建议" in detail.markdown
    assert detail.ask_id is not None

    # 2. 验证三大红线自动创建了带 TaskBlock 的请示，且尚未执行任何重启
    ask = ctx.store.asks.require(detail.ask_id)
    assert ask.status == "open"
    assert isinstance(ask.blocks, TaskBlock)
    assert ask.blocks.tsk_id == "tsk_cpa_001"
    assert ask.blocks.action_kind == "service_restart"
    assert approved_calls == []

    # 3. 模拟主人在控制台点头“同意”，验证闭环放行
    answered = await ctx.gate.answer(ask.id, "同意", "允许重启", "console")
    assert answered.status == "answered"
    assert approved_calls == [("tsk_cpa_001", "service_restart")]
    final_task = ctx.store.tasks.require("tsk_cpa_001")
    assert final_task.status == "done"
    assert reports.read_report(ctx.store.path, rel_path).status == "approved"


def test_console_reports_http_endpoints(demo_config, tmp_path):
    from fastapi.testclient import TestClient
    from hypo_agent.core import create_app

    app = create_app(demo_config, tmp_path / "console-reports-data")
    token = app.state.ctx.config.current.runtime.console_token
    saved = reports.save_report(
        app.state.ctx.store.path,
        title="CPA 排查报告",
        markdown="# CPA 排查\n\n一切正常。",
        summary="CPA 运行正常。",
        machine="shared-host",
        driver="codex",
        model="gpt-6.2-sol",
        report_model="gemini-4-neon",
    )
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {token}"}
    listed = client.get("/v1/console/reports", headers=headers)
    assert listed.status_code == 200
    assert any(item["rel_path"] == saved.rel_path for item in listed.json()["items"])

    fetched = client.get(f"/v1/console/reports/{saved.rel_path}", headers=headers)
    assert fetched.status_code == 200
    assert "一切正常" in fetched.json()["markdown"]

    bad = client.get("/v1/console/reports/../../etc/passwd", headers=headers)
    assert bad.status_code in (400, 404)


@pytest.mark.asyncio
async def test_codex_partial_output_with_nonzero_exit_returns_failed(tmp_path):
    fake_codex = tmp_path / "fail_after_msg.py"
    fake_codex.write_text(
        """#!/usr/bin/env python3
import json, sys
_ = sys.stdin.read()
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "checking..."}}), flush=True)
sys.exit(1)
""",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)
    from hypo_agent.config.runtime import default_model_profiles
    codex = CodexDriver(binary=str(fake_codex))
    res = await codex.run(
        prompt="check",
        machine=Machine(machine="shared-host", scope="public_service", transport="local", workspace=str(tmp_path)),
        profile=default_model_profiles()["codex_terra"],
        budget=WorkerBudget(max_steps=5, timeout_s=15),
        cwd=str(tmp_path),
    )
    assert res.status == "failed"


@pytest.mark.asyncio
async def test_chat_approval_executes_real_codex_fix_and_reconciles_orphans(ctx):
    ctx.config.current.executors.redline_actions = [
        "delete_data", "auth_secret_change", "core_code_deploy", "service_restart",
    ]
    ctx.config.current.executors.machines = [
        Machine(machine="shared-host", scope="public_service", transport="local", drivers=["codex", "agy_acp"]),
        Machine(machine="personal-host", scope="personal_only", transport="local", drivers=["codex"]),
    ]
    ctx.config.current.executors.budget = WorkerBudget(max_steps=10, timeout_s=30, max_concurrent=2, cooldown_s=0)

    calls = []

    class DualCodex:
        async def run(self, *, prompt, machine, profile, budget, cwd, sandbox="danger-full-access", on_progress=None, **_):
            calls.append((sandbox, profile.model))
            if "重启线上核心公共服务" in prompt:
                return WorkerRunResult(
                    status="needs_approval",
                    summary="查到 CPA 池卡住，建议重启。",
                    report_markdown="# CPA 排查\n\n建议重启。",
                    session_ref="thr_1",
                    steps_used=1,
                    driver="codex",
                    model=profile.model,
                    proposed_action=ProposedAction(
                        action_kind="service_restart",
                        subject="重启 example-api.service",
                        before="池卡住",
                        after="重启服务",
                        command_or_plan="systemctl --user restart example-api.service",
                        target_machine=machine.machine,
                    ),
                )
            return WorkerRunResult(
                status="done",
                summary="已执行重启，复核服务 active/running 且接口返回 200。",
                report_markdown="# 执行与复核结果\n\n服务已恢复正常。",
                session_ref="thr_2",
                steps_used=1,
                driver="codex",
                model=profile.model,
            )

    manager = WorkerManager(ctx, codex_driver=DualCodex())
    ctx.worker_manager = manager
    ctx.ask_hooks.append(manager.on_ask_answered)
    node = ctx.nodes.director()

    # 普通群闲聊不是本人指令，自动选机不能优先选私人机。
    casual_group = Delivery(
        id="dlv_casual_grp",
        trace_id="bat_casual_grp",
        node_id=node.id,
        events=[],
        tags=Tags(
            person=PersonTag(person_id="ps_owner", known=True, level=4),
            from_owner=True,
            to_assistant=False,
            matter=Matter(category="ops", about_owner=0.9, needs_action=0.9, urgent=0.5),
            owner_node=[],
            route=Route(action="director", node_id=node.id, reason="ops"),
        ),
        expect="reply",
    )
    direct_owner = manager._is_direct_owner_command(casual_group)
    assert not direct_owner
    cfg = ctx.config.current.executors
    cfg.machines.reverse()
    assert resolve_machine(cfg, Executor(kind="codex"), from_owner=direct_owner).machine == "shared-host"
    ctx.store.deliveries.put(casual_group)
    await manager.spawn(
        node, casual_group,
        WorkerSpawnArgs(title="检查私人机", brief="随便聊聊",
                        executor=Executor(kind="codex", machine="personal-host", mode="propose_fix")),
        "tsk_personal_unapproved",
    )
    personal = await manager.wait_task("tsk_personal_unapproved", timeout=5)
    assert not manager._verified_task_owner(personal, casual_group)
    assert personal.executor.machine == "personal-host"
    assert personal.status == "failed" and "尚未执行" in personal.last_note
    assert len(calls) == 1
    calls.clear()

    # 真实生产闭环（无 approved_hook）：微信回复“同意”后自动执行修复！
    delivery = Delivery(
        id="dlv_cpa_chat_exec",
        trace_id="bat_cpa_chat_exec",
        node_id=node.id,
        events=[],
        tags=_tags(from_owner=False),
        expect="reply",
    )
    ctx.store.deliveries.put(delivery)
    await manager.spawn(
        node,
        delivery,
        WorkerSpawnArgs(
            title="学弟 CPA 报错自动执行验收",
            brief="检查 CPA 并在批准后重启",
            executor=Executor(kind="codex", machine="shared-host", profile="codex_sol"),
        ),
        "tsk_chat_exec_01",
    )
    t1 = await manager.wait_task("tsk_chat_exec_01", timeout=5)
    assert t1.status == "waiting_owner"
    ask = next(a for a in ctx.store.asks.list(status="open", limit=None)
               if isinstance(a.blocks, TaskBlock) and a.blocks.tsk_id == "tsk_chat_exec_01")

    # 通过微信聊天（via="chat"）回复同意，不依赖控制台！
    await ctx.gate.answer(ask.id, "同意", "微信同意重启", "chat")
    t2 = await manager.wait_task("tsk_chat_exec_01", timeout=5)
    assert t2.status == "done"
    assert "复核服务 active/running" in t2.last_note
    assert calls == [("danger-full-access", ctx.config.current.executors.model_profiles["codex_sol"].model)] * 2
    assert len(t2.outputs) == 2
    assert reports.read_report(ctx.store.path, t2.outputs[0]).status == "executed"

    # 重启孤儿任务收敛测试
    from hypo_agent.schema import Task
    ctx.store.tasks.put(Task(
        id="tsk_orphan_1", trace_id="bat_orphan", owner_node=node.id,
        title="崩溃遗留任务", brief="test", executor=Executor(kind="codex", machine="shared-host"),
        status="running", updated_at=ctx.now(),
    ))
    assert manager.reconcile_orphaned_tasks() == 1
    assert ctx.store.tasks.require("tsk_orphan_1").status == "failed"


