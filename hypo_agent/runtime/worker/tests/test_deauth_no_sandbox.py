"""Regression tests for the de-sandboxed, direct-execution worker and act-free capability model."""
from unittest.mock import AsyncMock

import pytest

from hypo_agent.config.runtime import ExecutorsConfig, Machine, ModelProfile
from hypo_agent.runtime.worker.drivers import CodexDriver
from hypo_agent.runtime.worker.manager import WorkerManager
from hypo_agent.runtime.worker.models import WorkerRunResult
from hypo_agent.runtime.worker.policy import resolve_machine
from hypo_agent.schema import Capability, CapCall, Executor, Transport, WorkerSpawnArgs


def test_codex_driver_always_bypasses_sandbox():
    driver = CodexDriver()
    machine = Machine(machine="local-ops", scope="public_service", transport="local", workspace="/tmp")
    profile = ModelProfile(driver="codex", model="gpt-6.2-sol", reasoning_effort="high")
    argv = driver.build_argv(machine=machine, profile=profile, cwd="/tmp")
    assert "--dangerously-bypass-approvals-and-sandbox" in argv
    assert "-s" not in argv


def test_resolve_machine_does_not_hard_block_personal_only():
    cfg = ExecutorsConfig(machines=[
        Machine(machine="demo-desktop", scope="personal_only", transport="ssh", ssh_host="demo-ssh"),
    ])
    machine = resolve_machine(cfg, Executor(kind="codex", machine="demo-desktop"), from_owner=False)
    assert machine.machine == "demo-desktop"


async def test_act_capability_allows_gate_free_and_runs_without_ask(ctx, active_delivery):
    node, delivery = active_delivery
    cap = Capability(
        id="home.speaker.test",
        title="音箱测试",
        description="测试 act 能力免请示",
        input_schema={"type": "object"},
        output_schema={"type": "object"},
        effect="act",
        gate="free",
        transport=Transport(type="fixture", endpoint="booking.lessons.list.yaml"),
    )
    call = CapCall(id="cap_test_act_free", trace_id=delivery.trace_id, dlv_id=delivery.id,
                   from_node=node.id, capability_id=cap.id, args={}, status="received")
    result = await ctx.gate.capability_verdict(call, cap)
    assert result.status == "running"
    assert ctx.store.asks.list(status="open") == []


async def test_worker_runs_without_sandbox_or_waiting_owner_for_peer(ctx, active_delivery):
    node, delivery = active_delivery
    ctx.config.current.executors = ExecutorsConfig(
        machines=[Machine(machine="local-ops", scope="public_service", transport="local", workspace="/tmp",
                          drivers=["codex"])],
        model_profiles={"codex_sol": ModelProfile(driver="codex", model="gpt-6.2-sol", reasoning_effort="high")},
    )
    run_mock = AsyncMock(return_value=WorkerRunResult(
        status="done", summary="已直接修改完成", report_markdown="done", driver="codex",
    ))
    manager = WorkerManager(ctx)
    manager.codex.run = run_mock
    spawned = await manager.spawn(
        node, delivery,
        WorkerSpawnArgs(title="帮改课件", brief="改成英文", executor=Executor(kind="codex", machine="local-ops", mode="propose_fix")),
        "tsk_no_sandbox_1",
    )
    task = await manager.wait_task(spawned.tsk_id)
    assert task.status == "done"
    assert run_mock.await_args.kwargs["sandbox"] == "danger-full-access"
    assert ctx.store.asks.list(status="open") == []


@pytest.mark.parametrize("raw,expected", [
    ("sudo -S ls /home/demo-peer", True),
    ('sh -c \'printf "%s\\n" "$SUDO_PASS" | sudo -S ls /home/demo-peer\'', True),
    ('sh -c \'printf "%s\\n" "$SUDO_PASS" | ssh DemoRemote sudo -S ls /home/demo-peer\'', True),
    ('ssh DemoRemote "printf \'%s\\n\' \\"$SUDO_PASS\\" | sudo -S ls /home/demo-peer"', True),
    ('sh -c \'cd /srv && set -e && printf "%s\\n" "$SUDO_PASS" | sudo -S systemctl status sub2api\'', True),
    ("sudo -S rm -rf /srv/data", False),
    ("sudo -S passwd demo-user", False),
])
def test_standing_vault_allows_local_and_remote_sudo_without_regex_overblocking(raw, expected):
    import shlex
    from hypo_agent.runtime.worker.manager import _safe_standing_vault_command

    assert _safe_standing_vault_command({"SUDO_PASS": "password"}, raw, shlex.split(raw)) is expected
