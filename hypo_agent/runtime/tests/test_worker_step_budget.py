import asyncio
import os
import signal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hypo_agent.config.runtime import Machine, ModelProfile, WorkerBudget
from hypo_agent.runtime.worker import AcpDriver, CodexDriver, ZCodeDriver
from hypo_agent.runtime.worker.drivers import _terminate_proc, _wrap_ssh_argv
from hypo_agent.schema import Executor, WorkerSpawnArgs, new_id


async def test_uncapped_codex_times_out_when_child_closes_stdout_without_exiting(tmp_path):
    binary = tmp_path / "codex"
    binary.write_text("#!/usr/bin/env python3\nimport os, time\nos.close(1)\ntime.sleep(10)\n")
    binary.chmod(0o700)
    budget = WorkerBudget().model_copy(update={"timeout_s": 0.2})
    assert budget.max_steps is None

    result = await asyncio.wait_for(CodexDriver(binary=str(binary)).run(
        prompt="Check", machine=Machine(machine="fixture"), profile=ModelProfile(driver="codex", model="test"),
        budget=budget, cwd=str(tmp_path),
    ), timeout=5)
    assert result.status == "timed_out"
    assert result.error == "timeout"


def test_optional_worker_timeout_and_ssh_keepalive():
    assert WorkerBudget().timeout_s is None
    assert WorkerBudget(timeout_s=None).timeout_s is None
    assert WorkerBudget(timeout_s=7201).timeout_s == 7201
    argv = _wrap_ssh_argv(Machine(machine="remote", transport="ssh", ssh_host="example.test"), ["true"])
    assert argv[1:-2] == ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                          "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3"]


async def test_terminate_proc_without_pid():
    proc = SimpleNamespace(returncode=None, terminate=Mock(), kill=Mock(), wait=AsyncMock(return_value=0))
    await _terminate_proc(proc)
    proc.terminate.assert_called_once()
    proc.kill.assert_not_called()


async def test_terminate_proc_escalates_group_and_closes_pipes(monkeypatch):
    monkeypatch.setattr(os, "getpgrp", lambda: 9999)
    signals = []
    monkeypatch.setattr(os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    proc = SimpleNamespace(pid=1234, returncode=None, stdout=Mock(), stderr=Mock(),
                           wait=AsyncMock(side_effect=[TimeoutError, 0]))
    await _terminate_proc(proc)
    assert signals == [(1234, signal.SIGTERM), (1234, signal.SIGKILL)]
    proc.stdout._transport.close.assert_called_once()
    proc.stderr._transport.close.assert_called_once()


@pytest.mark.parametrize("driver", ["codex", "acp", "zcode"])
@pytest.mark.parametrize("timeout", [None, 0.2])
async def test_local_driver_optional_timeout_and_session(tmp_path, driver, timeout):
    binary = tmp_path / driver
    binary.write_text("""#!/usr/bin/env python3
import json, os, sys, time
assert os.getsid(0) == os.getpid()
if os.path.exists(__file__ + ".sleep"):
    time.sleep(10)
if __file__.endswith("acp"):
    for line in sys.stdin:
        request = json.loads(line)
        if request["method"] == "session/prompt":
            print(json.dumps({"method":"session/update", "params":{"update":{
                "sessionUpdate":"agent_message_chunk", "content":{"type":"text", "text":"finished"}}}}))
        print(json.dumps({"id":request["id"], "result":{"sessionId":"fixture"}}), flush=True)
elif __file__.endswith("codex"):
    sys.stdin.read()
    print(json.dumps({"type":"item.completed", "item":{"type":"agent_message", "text":"finished"}}))
else:
    print(json.dumps({"response":"finished"}))
""")
    binary.chmod(0o700)
    budget = WorkerBudget()
    if timeout is not None:
        (tmp_path / (driver + ".sleep")).touch()
        budget = budget.model_copy(update={"timeout_s": timeout})
    worker = {"codex": CodexDriver, "acp": AcpDriver, "zcode": ZCodeDriver}[driver](binary=str(binary))
    result = await asyncio.wait_for(worker.run(
        prompt="Check", machine=Machine(machine="fixture"), profile=ModelProfile(driver=driver, model="test"),
        budget=budget, cwd=str(tmp_path),
    ), timeout=5)
    if timeout is None:
        assert (result.status, result.report_markdown) == ("done", "finished")
    else:
        assert result.status == "timed_out"


@pytest.mark.parametrize("timeout, expected", [(None, "done"), (0.2, "timed_out")])
async def test_manager_passes_optional_budget_to_codex(ctx, active_delivery, tmp_path, monkeypatch, timeout, expected):
    binary = tmp_path / "codex"
    binary.write_text("""#!/bin/sh
cat >/dev/null
if [ -f "$0.sleep" ]; then sleep 10; fi
echo '{"type":"item.completed","item":{"type":"agent_message","text":"finished"}}'
""")
    binary.chmod(0o700)
    cfg = ctx.config.current.executors
    cfg.machines = [Machine(machine="fixture", drivers=["codex"])]
    assert cfg.budget.timeout_s is None
    if timeout is not None:
        (tmp_path / "codex.sleep").touch()
        cfg.budget = cfg.budget.model_copy(update={"timeout_s": timeout})
    manager = ctx.worker_manager
    monkeypatch.setattr(manager, "codex", CodexDriver(binary=str(binary)))
    monkeypatch.setattr(ctx.runtime, "deliver", AsyncMock())
    node, delivery = active_delivery
    task_id = new_id("tsk")
    await manager.spawn(node, delivery, WorkerSpawnArgs(
        title="Check", brief="Check fixture", executor=Executor(kind="codex"),
    ), task_id)
    task = await manager.wait_task(task_id, timeout=5)
    assert task.status == expected, task.last_note


async def test_terminate_proc_reaps_group_after_leader_exits(tmp_path):
    marker = tmp_path / "survived"
    proc = await asyncio.create_subprocess_exec(
        "/bin/sh", "-c", '(trap "" TERM; sleep 0.4; touch survived) & exit 0',
        cwd=tmp_path, start_new_session=True, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    async with asyncio.timeout(2):
        while proc.returncode is None:
            await asyncio.sleep(0.01)
        await _terminate_proc(proc, force_group=True)
        await proc.wait()
    await asyncio.sleep(0.5)
    assert not marker.exists()


@pytest.mark.parametrize("pid", [0, 1, os.getpgrp()])
async def test_terminate_proc_never_signals_own_or_reserved_group(monkeypatch, pid):
    killpg = Mock()
    monkeypatch.setattr(os, "killpg", killpg)
    proc = SimpleNamespace(pid=pid, returncode=None, terminate=Mock(), kill=Mock(),
                           wait=AsyncMock(side_effect=[TimeoutError, 0]))
    await _terminate_proc(proc, force_group=True)
    killpg.assert_not_called()
    proc.terminate.assert_called_once()
    proc.kill.assert_called_once()


async def test_normal_exit_leaves_group_and_transports_alone(monkeypatch):
    killpg = Mock()
    monkeypatch.setattr(os, "killpg", killpg)
    proc = SimpleNamespace(pid=1234, returncode=0, stdout=Mock(), stderr=Mock())
    await _terminate_proc(proc)
    killpg.assert_not_called()
    proc.stdout._transport.close.assert_not_called()
    proc.stderr._transport.close.assert_not_called()


async def test_codex_leaves_intentional_background_job_running(tmp_path):
    binary = tmp_path / "codex"
    binary.write_text("""#!/bin/sh
cat >/dev/null
(sleep 0.2; touch "$0.finished") </dev/null >/dev/null 2>&1 &
echo '{"type":"item.completed","item":{"type":"agent_message","text":"finished"}}'
""")
    binary.chmod(0o700)
    result = await CodexDriver(binary=str(binary)).run(
        prompt="Check", machine=Machine(machine="fixture"), profile=ModelProfile(driver="codex", model="test"),
        budget=WorkerBudget(), cwd=str(tmp_path),
    )
    assert result.status == "done"
    async with asyncio.timeout(2):
        while not (tmp_path / "codex.finished").exists():
            await asyncio.sleep(0.02)


async def test_codex_cancellation_after_parent_exit_reaps_descendant(tmp_path, monkeypatch):
    binary = tmp_path / "codex"
    binary.write_text("""#!/bin/sh
cat >/dev/null
(trap "" TERM; sleep 0.5; touch "$0.survived") &
exit 0
""")
    binary.chmod(0o700)
    started = asyncio.get_running_loop().create_future()
    create = asyncio.create_subprocess_exec

    async def track(*args, **kwargs):
        proc = await create(*args, **kwargs)
        started.set_result(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", track)
    task = asyncio.create_task(CodexDriver(binary=str(binary)).run(
        prompt="Check", machine=Machine(machine="fixture"), profile=ModelProfile(driver="codex", model="test"),
        budget=WorkerBudget(), cwd=str(tmp_path),
    ))
    async with asyncio.timeout(2):
        proc = await started
        while proc.returncode is None:
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await asyncio.sleep(0.6)
    assert not (tmp_path / "codex.survived").exists()
