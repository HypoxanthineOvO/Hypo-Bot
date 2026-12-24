import asyncio
import json
from pathlib import Path
import re
import shlex
import sys
from unittest.mock import AsyncMock

import pytest

from hypo_agent import reports
from hypo_agent.config.runtime import ExecutorsConfig, Machine, ModelProfile, WorkerBudget, default_model_profiles
from hypo_agent.runtime.worker import AcpDriver, AgyAcpDriver, ProposedAction, WorkerManager, WorkerRunResult, ZCodeDriver
from hypo_agent.runtime.worker.policy import resolve_machine, resolve_profile, resolve_report_profile
from hypo_agent.schema import AgentError, Delivery, Executor, FileRef, Label, NodeCard, TaskBlock, WorkerSpawnArgs, new_id


@pytest.mark.parametrize(("allow_writes", "allow_option", "strip_ssh", "expected"), [
    (False, True, True, {"outcome": "cancelled"}),
    (True, False, False, {"outcome": "cancelled"}),
    (True, True, False, {"outcome": "selected", "optionId": "yes"}),
])
async def test_acp_custom_stdio_and_permissions(tmp_path, monkeypatch, allow_writes, allow_option, strip_ssh, expected):
    script = tmp_path / "agent.py"
    script.write_text("""
import json, os, sys

def send(payload):
    print(json.dumps(payload), flush=True)

for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    result = {}
    if method == "session/new":
        result = {"sessionId": "acp-session"}
    if method == "session/prompt":
        options = [{"kind": "reject_once", "optionId": "no"}]
        if os.environ["FIXTURE_ALLOW"] == "yes":
            options += [{"kind": "allow_once", "optionId": "yes"},
                        {"kind": "allow_always", "optionId": "later"}]
        send({"id": "permission", "method": "session/request_permission", "params": {"options": options}})
        reply = json.loads(sys.stdin.readline())
        assert reply["id"] == "permission"
        observed = json.dumps({
            "ssh": [os.environ.get(x) for x in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")],
            "args": sys.argv[1:],
            "outcome": reply["result"]["outcome"],
        })
        send({"method": "session/update", "params": {"update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": observed},
        }}})
    send({"id": request["id"], "result": result})
""", encoding="utf-8")
    for name in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"):
        monkeypatch.setenv(name, "parent")
    profile = ModelProfile(
        driver="acp", model="fixture/model", binary=sys.executable,
        args=[str(script), "custom", "--stdio"], strip_ssh_env=strip_ssh,
        extra_env={"FIXTURE_ALLOW": "yes" if allow_option else "no", "SSH_TTY": "override"},
    )
    assert AcpDriver is AgyAcpDriver
    result = await AcpDriver(binary="ignored-by-profile").run(
        prompt="test", machine=Machine(machine="fixture"), profile=profile, budget=WorkerBudget(),
        cwd=str(tmp_path), allow_writes=allow_writes,
    )
    assert (result.status, result.driver, result.session_ref) == ("done", "acp", "acp-session")
    assert json.loads(result.report_markdown) == {
        "ssh": [None, None, None] if strip_ssh else ["parent", "parent", "override"],
        "args": ["custom", "--stdio"],
        "outcome": expected,
    }


async def test_acp_missing_executable(tmp_path):
    args = dict(prompt="test", machine=Machine(machine="fixture"), budget=WorkerBudget(), cwd=str(tmp_path))
    for binary, error in ((None, "binary_missing"), (str(tmp_path / "missing"), "FileNotFoundError")):
        result = await AcpDriver().run(**args, profile=ModelProfile(driver="acp", model="test", binary=binary))
        assert (result.status, result.driver, result.error) == ("failed", "acp", error)


@pytest.fixture
def zcode_command(tmp_path):
    script = tmp_path / "fake-zcode"
    script.write_text(f"""#!{sys.executable}
import json, os, pathlib, sys, time
assert sys.argv[1:-1] == ["--model", "fixture-model", "--mode", "yolo", "--json", "--prompt"]
raw = os.environ.get("FIXTURE_STDOUT")
if sys.argv[-1] == "timeout":
    time.sleep(60)
elif sys.argv[-1] == "failure":
    sys.exit(7)
elif raw is not None:
    print(raw)
else:
    print(json.dumps({{"response": json.dumps({{
        "config": os.environ["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"],
        "marker": os.environ["FIXTURE_MARKER"],
        "cwd": str(pathlib.Path.cwd()),
        "runtime_dir": os.environ["XDG_RUNTIME_DIR"],
        "harness": os.environ["HYPO_VAULT_HARNESS"],
    }}), "session_id": "fixture-session"}}))
""", encoding="utf-8")
    script.chmod(0o700)
    return script


async def test_zcode_local_environment_and_remote_argv(tmp_path, zcode_command, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.delenv("HYPO_VAULT_HARNESS", raising=False)
    profile = ModelProfile(driver="zcode", model="fixture-model", provider_config_file="~/provider.config",
                           extra_env={"FIXTURE_MARKER": "test"})
    local = Machine(machine="local", drivers=["zcode"])
    driver = ZCodeDriver(binary=str(zcode_command))
    result = await driver.run(prompt="test", machine=local, profile=profile, budget=WorkerBudget(), cwd=str(tmp_path))
    assert (result.status, result.driver, result.session_ref) == ("done", "zcode", "fixture-session")
    assert json.loads(result.report_markdown) == {
        "config": str(tmp_path / "provider.config"), "marker": "test", "cwd": str(tmp_path),
        "runtime_dir": str(tmp_path), "harness": "hypo-agent-worker",
    }

    remote = Machine(machine="remote", transport="ssh", ssh_host="machine.test", ssh_user="worker")
    prompt = "空格 ' 引号"
    argv = driver.build_argv(machine=remote, profile=profile, prompt=prompt)
    assert argv[0] == "ssh"
    assert argv[-2] == "worker@machine.test"
    assert shlex.split(argv[-1]) == ["zcode", "--model", "fixture-model", "--mode", "yolo", "--json", "--prompt", prompt]
    profile.binary = "/remote/bin/custom zcode"
    assert shlex.split(driver.build_argv(machine=remote, profile=profile, prompt=prompt)[-1])[0] == profile.binary


@pytest.mark.parametrize(("raw", "text", "session_id"), [
    ('{"response":"result","session_id":"session"}', "result", "session"),
    ('{"session_id":"session"}\n{"response":"result"}', "result", "session"),
    ('log {not json}\nembedded {"response":"result","session_id":"session"} done', "result", "session"),
    ("plain stdout", "plain stdout", None),
])
async def test_zcode_output_formats(tmp_path, zcode_command, raw, text, session_id):
    profile = ModelProfile(driver="zcode", model="fixture-model", extra_env={"FIXTURE_STDOUT": raw})
    result = await ZCodeDriver(binary=str(zcode_command)).run(
        prompt="test", machine=Machine(machine="fixture"), profile=profile, budget=WorkerBudget(), cwd=str(tmp_path),
    )
    assert (result.status, result.report_markdown, result.session_ref) == ("done", text, session_id)


async def test_zcode_timeout_exit_and_cancellation(tmp_path, zcode_command, monkeypatch):
    driver = ZCodeDriver(binary=str(zcode_command))
    args = dict(machine=Machine(machine="fixture"), profile=ModelProfile(driver="zcode", model="fixture-model"),
                cwd=str(tmp_path))
    result = await driver.run(prompt="failure", budget=WorkerBudget(), **args)
    assert (result.status, result.error) == ("failed", "exit_7")
    result = await driver.run(prompt="timeout", budget=WorkerBudget().model_copy(update={"timeout_s": .1}), **args)
    assert (result.status, result.error) == ("timed_out", "timeout")

    started = asyncio.Event()
    create = asyncio.create_subprocess_exec
    children = []

    async def track(*args, **kwargs):
        proc = await create(*args, **kwargs)
        children.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", track)
    task = asyncio.create_task(driver.run(
        prompt="timeout", budget=WorkerBudget(), on_progress=lambda *_: started.set(), **args,
    ))
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert children[0].returncode is not None


async def test_empty_machines_only_registers_simulated_work(ctx, active_delivery):
    node, delivery = active_delivery
    ctx.config.current.executors.machines = []
    args = WorkerSpawnArgs(title="核对", brief="测试", executor=Executor(kind="acp"))
    ctx.config.current.runtime.backend = "pi"
    with pytest.raises(AgentError, match="未配置执行器"):
        await ctx.worker_manager.spawn(node, delivery, args, "tsk_empty")
    assert ctx.store.tasks.get("tsk_empty") is None
    ctx.config.current.runtime.backend = "fake"
    await ctx.worker_manager.spawn(node, delivery, args, "tsk_fake")
    assert ctx.store.tasks.get("tsk_fake").status == "running"


def test_worker_policy_prefers_configured_drivers_and_preserves_acp_legacy():
    legacy = Machine(machine="legacy", drivers=["codex"])
    acp = Machine(machine="acp-machine", drivers=["acp"])
    zcode = Machine(machine="zcode-machine", drivers=["zcode"])
    cfg = ExecutorsConfig(machines=[legacy, acp, zcode])
    assert resolve_machine(cfg, Executor(kind="acp"), from_owner=False) == legacy
    assert resolve_profile(cfg, Executor(kind="acp", urgent=True), legacy) == cfg.model_profiles["codex_sol_ultrafast"]
    office = default_model_profiles()["pi_office"].model
    assert office == "openai-compatible/gpt-6.3-astra"
    provider = (Path(__file__).resolve().parents[1] / "pi_host/src/provider.ts").read_text()
    defaults = re.search(r'HYPO_PI_CPA_MODELS \?\? "([^"]+)"', provider)
    assert defaults and office.split("/")[1] in defaults[1].split(",")
    cfg.model_profiles["custom-acp"] = ModelProfile(driver="acp", model="fixture-model")
    cfg.model_profiles["custom-zcode"] = ModelProfile(driver="zcode", model="fixture-model")
    for kind, machine in (("acp", acp), ("zcode", zcode)):
        executor = Executor(kind=kind, report_profile=f"custom-{kind}")
        assert resolve_machine(cfg, executor, from_owner=False) == machine
        assert resolve_profile(cfg, executor, machine) == cfg.model_profiles[f"custom-{kind}"]
        assert resolve_report_profile(cfg, executor) == cfg.model_profiles[f"custom-{kind}"]


@pytest.mark.parametrize(("primary", "polish"), [("acp", "zcode"), ("zcode", "acp")])
async def test_manager_dispatches_initial_polish_and_approved(ctx, active_delivery, primary, polish):
    machine = Machine(machine="fixture", drivers=["acp", "zcode"])
    cfg = ctx.config.current.executors
    cfg.machines = [machine]
    cfg.redline_actions = ["data_write"]
    cfg.model_profiles = {
        kind: ModelProfile(driver=kind, model=f"fixture-{kind}") for kind in ("acp", "zcode")
    }
    proposal = ProposedAction(action_kind="data_write", subject="测试批准路径", target_machine=machine.machine)
    primary_driver = AsyncMock()
    primary_driver.run.side_effect = [
        WorkerRunResult(status="needs_approval", summary="初始报告", report_markdown="# 取证", driver=primary,
                        model=cfg.model_profiles[primary].model, session_ref="initial-session", proposed_action=proposal),
        WorkerRunResult(status="done", summary="批准后完成", report_markdown="# 执行结果", driver=primary,
                        model=cfg.model_profiles[primary].model),
    ]
    polish_driver = AsyncMock()
    polish_driver.run.return_value = WorkerRunResult(
        status="done", summary="整理报告", report_markdown="# 整理报告", driver=polish,
        model=cfg.model_profiles[polish].model,
    )
    drivers = {primary: primary_driver, polish: polish_driver}
    manager = WorkerManager(ctx, agy_driver=drivers["acp"], zcode_driver=drivers["zcode"])
    original_manager = ctx.worker_manager
    hook_index = ctx.ask_hooks.index(original_manager.on_ask_answered)
    ctx.worker_manager = manager
    ctx.ask_hooks[hook_index] = manager.on_ask_answered
    try:
        node, delivery = active_delivery
        tsk = "tsk_wave_c_dispatch"
        await manager.spawn(node, delivery, WorkerSpawnArgs(
            title="驱动分派", brief="测试实际任务流", executor=Executor(kind=primary, report_profile=polish),
        ), tsk)
        task = await manager.wait_task(tsk, timeout=5)
        assert task.status == "waiting_owner"
        assert task.executor.ref == "initial-session"
        ask = next(ask for ask in ctx.store.asks.list(status="open")
                   if isinstance(ask.blocks, TaskBlock) and ask.blocks.tsk_id == tsk)
        await ctx.gate.answer(ask.id, "同意", "通过测试批准", "chat")
        task = await manager.wait_task(tsk, timeout=5)
        assert task.status == "done"
        assert len(task.outputs) == 2
        assert reports.read_report(ctx.store.path, task.outputs[0]).report_model == cfg.model_profiles[polish].model
        assert reports.read_report(ctx.store.path, task.outputs[1]).driver == primary
        assert [call.kwargs["allow_writes"] for call in drivers["acp"].run.call_args_list] == (
            [False, True] if primary == "acp" else [False])
        assert drivers["zcode"].run.await_count == (2 if primary == "zcode" else 1)
    finally:
        await manager.stop()
        ctx.worker_manager = original_manager
        ctx.ask_hooks[hook_index] = original_manager.on_ask_answered


@pytest.mark.parametrize("driver", ["codex", "pi_worker"])
async def test_worker_spawn_resolves_visible_original_and_remembers_labels(ctx, active_delivery, driver):
    node, delivery = active_delivery
    ctx.config.current.gate.enforce_label_levels = True
    ctx.config.current.executors.machines = [Machine(machine="fixture", drivers=[driver])]
    original = ctx.store.path / "files" / "original.xlsx"
    original.write_bytes(b"original attachment")
    label = Label(info_class="money", node_id=node.id)
    ref = FileRef(id=new_id("fil"), path=original.name, name="原始资料.xlsx",
                  mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                  size=original.stat().st_size, origin=delivery.id, labels=[label])
    ctx.store.files.put(ref)
    worker = AsyncMock()
    worker.run.return_value = WorkerRunResult(status="done", summary="已读取", driver=driver)
    manager = WorkerManager(ctx, codex_driver=worker, pi_driver=worker)
    args = WorkerSpawnArgs(title="读原件", brief="核对附件", executor=Executor(kind=driver), inputs=[ref.id, "保留"])
    try:
        await manager.spawn(node, delivery, args, "tsk_visible")
        assert (await manager.wait_task("tsk_visible", timeout=5)).status == "done"
        prompt = worker.run.await_args.kwargs["prompt"]
        assert f"{ref.id}（已登记原文件，只读：{original.resolve()}" in prompt
        assert ref.name in prompt and ref.mime in prompt and "保留" in prompt
        assert label in ctx.store.get_delivery_labels(delivery.id)
        assert label in ctx.store.nodes.require(node.id).seen_labels

        other = NodeCard(id=new_id("nd"), kind="manager", name="另一个节点", scope="测试")
        other_delivery = Delivery(id=new_id("dlv"), trace_id=delivery.trace_id, node_id=other.id,
                                  events=[], expect="note", status="submitted")
        ctx.store.nodes.put(other)
        ctx.store.deliveries.put(other_delivery)
        with pytest.raises(AgentError) as denied:
            await manager.spawn(other, other_delivery, args, "tsk_invisible")
        assert denied.value.error.code == "forbidden"
        assert ctx.store.tasks.get("tsk_invisible") is None and worker.run.await_count == 1
    finally:
        await manager.stop()


def test_wrap_ssh_argv_enforces_identities_only():
    from hypo_agent.runtime.worker.drivers import _wrap_ssh_argv

    machine = Machine(machine="remote", transport="ssh", ssh_host="example-host", ssh_user="demo-user", drivers=["codex"])
    argv = _wrap_ssh_argv(machine, ["echo", "hello world"])
    assert argv[0] == "ssh"
    assert "-o" in argv and "BatchMode=yes" in argv and "IdentitiesOnly=yes" in argv
    assert argv[-2] == "demo-user@example-host"
    assert argv[-1] == "echo 'hello world'"
