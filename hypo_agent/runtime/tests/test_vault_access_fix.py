import asyncio
import base64
import os
import shlex
import sys
import time
from datetime import datetime
from urllib.parse import quote
from unittest.mock import AsyncMock, call

import pytest

from hypo_agent.config.runtime import Machine, ModelProfile
from hypo_agent.runtime.worker import CodexDriver, ProposedAction, WorkerRunResult
from hypo_agent.runtime.worker.manager import _VAULT_SCRUB_WRAPPER, _extract_vault_env_command, _run_vault_subprocess
from hypo_agent.schema import Executor, TaskBlock, WorkerSpawnArgs, new_id


VAULT_COMMAND = (
    "passbridge env 'Fixture entry' --var PASSWORD=password --var 'API_KEY=service key' "
    "-- /bin/bash -c 'set -e; test -n \"$PASSWORD\"'"
)
LEGACY_VAULT_COMMAND = VAULT_COMMAND.replace("passbridge", "hypo-vault", 1)
LEADING_PROSE = "请本人确认条目和字段，并批准以下命令。获批后先核对目标路径的挂载状态。"
PROSE_COMMAND = f"{LEADING_PROSE}\n\n{VAULT_COMMAND}"
SMUGGLED_COMMAND = f"{VAULT_COMMAND}\nprintf unexpected"
HTTPS_QUERY = ('passbridge env fixture --var API_KEY=api_key -- '
               'sh -c \'curl -q -fsS -H "Authorization: Bearer $API_KEY" https://fixture.example/health\'')


@pytest.mark.parametrize("proposal", [
    VAULT_COMMAND,
    PROSE_COMMAND,
    f"  ```bash\n{VAULT_COMMAND}\n```  ",
    f"{LEADING_PROSE}\r\n\r\n```sh\r\n  {VAULT_COMMAND}\r\n```",
])
def test_extract_vault_env_command(proposal):
    assert _extract_vault_env_command(proposal) == VAULT_COMMAND


@pytest.mark.parametrize("proposal", [
    SMUGGLED_COMMAND,
    f"{VAULT_COMMAND}\n```\n# trailing comment",
    f"{VAULT_COMMAND}\n{VAULT_COMMAND}",
    f"条目信息含有 [已隐藏密钥]\n{VAULT_COMMAND}",
    f"{VAULT_COMMAND} [已隐藏密钥]",
    "passbridge get 'Fixture entry'",
    "passbridge env fixture -- printf missing-binding",
    "passbridge env fixture --var PASSWORD=password --",
    "  \n  ",
    None,
])
def test_reject_invalid_vault_env_command(proposal):
    assert _extract_vault_env_command(proposal) is None


@pytest.mark.parametrize("command", [VAULT_COMMAND, LEGACY_VAULT_COMMAND], ids=["passbridge", "legacy"])
async def test_default_vault_runner_executes_exact_argv_and_scrubs_both_streams(monkeypatch, command):
    process = AsyncMock()
    process.returncode = 7
    process.communicate.return_value = (b"password=fixture-value\n", b"token=fixture-token\n")
    create = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", create)

    assert await _run_vault_subprocess(command, cwd="/fixture") == (
        7, "password=[已隐藏密钥]\n", "token=[已隐藏密钥]\n",
    )
    create.assert_awaited_once_with(
        "passbridge", "env", "Fixture entry", "--var", "PASSWORD=password", "--var", "API_KEY=service key",
        "--", sys.executable, "-c", _VAULT_SCRUB_WRAPPER, '["PASSWORD", "API_KEY"]',
        "/bin/bash", "-c", 'set -e; test -n "$PASSWORD"', cwd="/fixture",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True,
    )


@pytest.mark.parametrize("parent_waits", [True, False])
async def test_vault_runner_times_out_with_descendant_pipes(tmp_path, parent_waits):
    child = "from pathlib import Path; import time; Path('child-started').touch(); time.sleep(2)"
    parent = (
        f"import subprocess, sys; child = subprocess.Popen([sys.executable, '-c', {child!r}]); "
        + ("child.wait()" if parent_waits else "")
    )
    command = shlex.join([sys.executable, "-c", parent])
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(_run_vault_subprocess(command, cwd=str(tmp_path)), timeout=0.20)
    assert time.monotonic() - started < 0.5
    assert (tmp_path / "child-started").is_file()


async def test_vault_runner_scrubs_injected_values_before_output(tmp_path, monkeypatch):
    raw = "unlabelled-raw-fixture-9876"
    other = "fixture / ü"
    fake_vault = tmp_path / "passbridge"
    fake_vault.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "assert os.environ['XDG_RUNTIME_DIR'] == '/fixture/xdg'\n"
        "assert os.environ['DBUS_SESSION_BUS_ADDRESS'] == 'unix:path=/fixture/bus'\n"
        f"os.environ.update(API_KEY={raw!r}, PASSWORD={other!r}, EMPTY='')\n"
        "argv = sys.argv[sys.argv.index('--') + 1:]\n"
        "os.execvp(argv[0], argv)\n"
    )
    fake_vault.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/fixture/xdg")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/fixture/bus")
    prefix = ["passbridge", "env", "fixture", "--var", "API_KEY=key",
              "--var", "PASSWORD=password", "--var", "EMPTY=empty", "--"]
    script = 'printf "%s\\n" "$API_KEY"; printf "%s\\n" "$API_KEY" >&2; exit 7'
    assert await _run_vault_subprocess(shlex.join([*prefix, "/bin/sh", "-c", script]), cwd=str(tmp_path)) == (
        7, "[已隐藏密钥]\n", "[已隐藏密钥]\n",
    )

    script = (
        "import base64, os, sys; from urllib.parse import quote; secret = os.environ['PASSWORD']; "
        "data = '\\n'.join((secret, quote(secret, safe=''), base64.b64encode(secret.encode()).decode())); "
        "print(data); print(data, file=sys.stderr)"
    )
    code, stdout, stderr = await _run_vault_subprocess(
        shlex.join([*prefix, sys.executable, "-c", script]), cwd=str(tmp_path),
    )
    for output in (stdout, stderr):
        assert all(secret not in output for secret in (other, quote(other, safe=""), base64.b64encode(other.encode()).decode()))
        assert output == "[已隐藏密钥]\n" * 3
    assert code == 0


async def test_scoped_vault_copy_pins_paths_and_refuses_existing_target(tmp_path, monkeypatch):
    fake_vault = tmp_path / "passbridge"
    fake_vault.write_text(f"#!{sys.executable}\n"
                          "import os, sys\n"
                          "argv = sys.argv[sys.argv.index('--') + 1:]\n"
                          "os.execvp(argv[0], argv)\n")
    fake_vault.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")
    project = tmp_path / "project"
    project.mkdir()
    source = project / "sample.txt"
    source.write_text("fixture sample")
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir(mode=0o700)
    target = sandbox / "copied.txt"

    async def copy(destination):
        command = shlex.join(["passbridge", "env", "fixture", "--var", "PASSWORD=password", "--",
                              "cp", "--no-clobber", "--", str(source), str(destination)])
        return (await _run_vault_subprocess(command, cwd=str(tmp_path), scoped_copy=True))[0]

    assert await copy(target) == 0
    assert target.read_text() == "fixture sample" and target.stat().st_mode & 0o777 == 0o600
    target.write_text("existing target")
    assert await copy(target) != 0 and target.read_text() == "existing target"

    redirected = tmp_path / "redirected"
    redirected.symlink_to(project, target_is_directory=True)
    assert await copy(redirected / "other.txt") != 0 and not (project / "other.txt").exists()
    source.unlink()
    source.symlink_to(target)
    assert await copy(sandbox / "other.txt") != 0 and list(sandbox.iterdir()) == [target]


@pytest.fixture
def vault_worker(ctx, monkeypatch):
    ctx.config.current.gate.dry_run = True
    ctx.config.current.executors.machines = [Machine(machine="test-codex", drivers=["codex"])]
    manager = ctx.worker_manager
    run = AsyncMock()
    deliver = AsyncMock()
    monkeypatch.setattr(manager, "vault_runner", AsyncMock(return_value=(0, "state=healthy", "token=fixture-token")))
    monkeypatch.setattr(manager.codex, "run", run)
    monkeypatch.setattr(ctx.runtime, "deliver", deliver)
    return manager, run, deliver


@pytest.fixture
def spawn_vault_worker(vault_worker, active_delivery):
    manager, run, _ = vault_worker
    node, delivery = active_delivery

    async def spawn(proposal, *, brief="只读排查"):
        run.side_effect = [
            WorkerRunResult(
                status="needs_approval", summary="取证完成", report_markdown="# 排查记录",
                driver="codex", model="fixture", session_ref="readonly-session",
                proposed_action=ProposedAction(
                    "vault_access", "核对服务状态", after="核对挂载状态", command_or_plan=proposal,
                ),
            ),
            WorkerRunResult(status="done", summary="核对完成", driver="codex", model="fixture"),
        ]
        task_id = new_id("tsk")
        await manager.spawn(node, delivery, WorkerSpawnArgs(
            title="核对服务", brief=brief, executor=Executor(kind="codex"),
        ), task_id)
        return await manager.wait_task(task_id, timeout=5)

    return spawn


@pytest.mark.parametrize("cli", ["passbridge", "hypo-vault"])
@pytest.mark.parametrize("stored_command", [VAULT_COMMAND, PROSE_COMMAND, SMUGGLED_COMMAND],
                         ids=["normalized", "legacy-prose", "legacy-smuggling"])
async def test_vault_proposal_normalized_before_approval(
    ctx, vault_worker, spawn_vault_worker, stored_command, cli,
):
    manager, run, _ = vault_worker
    command = VAULT_COMMAND.replace("passbridge", cli, 1)
    prose_command = PROSE_COMMAND.replace("passbridge", cli, 1)
    stored_command = stored_command.replace("passbridge", cli, 1)
    task = await spawn_vault_worker(prose_command, brief=prose_command)
    assert task.status == "waiting_owner" and run.await_count == 1
    assert run.await_args.kwargs["sandbox"] == "read-only"
    assert "只能执行只读检查" in run.await_args.kwargs["prompt"]
    key = "worker:proposal:" + task.id
    proposal = manager._meta_get(key)
    assert proposal["command_or_plan"] == command
    assert proposal["session_ref"] == "readonly-session"
    ask, = ctx.store.asks.list(trace_id=task.trace_id)
    assert isinstance(ask.blocks, TaskBlock) and ask.blocks.action_kind == "vault_access"
    assert ask.change.after == f"核对挂载状态\n{command}"

    if stored_command != command:
        manager._meta_put(key, {**proposal, "command_or_plan": stored_command})
    before_approval = ctx.now()
    await ctx.gate.answer(ask.id, "同意", None, "console")
    task = await manager.wait_task(task.id, timeout=5)
    if stored_command != command:
        assert task.status == "failed" and run.await_count == 1
        manager.vault_runner.assert_not_awaited()
        assert "敏感操作需要本人批准对应的具体请示" in task.last_note
    else:
        assert task.status == "done" and run.await_count == 2
        execution = run.await_args.kwargs
        assert execution["sandbox"] == "read-only"
        assert execution.get("resume_session_id") is None
        manager.vault_runner.assert_awaited_once_with(command, cwd=execution["cwd"])
        assert '"exit_code": 0, "stdout": "state=healthy", "stderr": "token=[已隐藏密钥]"' in execution["prompt"]
        assert all(text not in execution["prompt"] for text in (command, LEADING_PROSE, "fixture-token"))
        grant = manager._meta_get(f"worker:vault_grant:{task.id}")
        assert before_approval <= datetime.fromisoformat(grant.pop("approved_at")) <= ctx.now()
        assert grant == {"entry": "Fixture entry", "bindings": {"PASSWORD": "password", "API_KEY": "service key"}, "readonly": True,
                         "ask_id": ask.id}


def subsequent_vault_result(command, *, action_kind="vault_access"):
    return WorkerRunResult(status="needs_approval", summary="继续核验", driver="codex", model="fixture",
                           proposed_action=ProposedAction(action_kind, "继续核验", command_or_plan=command))


async def test_vault_grant_replays_two_readonly_commands_with_one_ask(ctx, vault_worker, spawn_vault_worker):
    manager, run, deliver = vault_worker
    task = await spawn_vault_worker(VAULT_COMMAND)
    ask, = ctx.store.asks.list(trace_id=task.trace_id)
    first = VAULT_COMMAND.replace("test -n", "test -z")
    second = VAULT_COMMAND.replace("set -e; ", "").replace("--var PASSWORD=password --var 'API_KEY=service key'",
                                                             "--var 'API_KEY=service key' --var PASSWORD=password")
    run.side_effect = [subsequent_vault_result(first), subsequent_vault_result(second),
                       WorkerRunResult(status="done", summary="核验完成", driver="codex", model="fixture")]

    await ctx.gate.answer(ask.id, "同意", None, "chat")
    assert (await manager.wait_task(task.id, timeout=5)).status == "done"
    assert run.await_count == 4
    assert [item.id for item in ctx.store.asks.list(trace_id=task.trace_id)] == [ask.id]
    assert manager.vault_runner.await_args_list == [
        call(command, cwd=run.await_args.kwargs["cwd"]) for command in (VAULT_COMMAND, first, second)
    ]
    for execution in run.await_args_list[1:]:
        assert execution.kwargs["sandbox"] == "read-only"
        assert "state=healthy" in execution.kwargs["prompt"]
        assert all(command not in execution.kwargs["prompt"] for command in (VAULT_COMMAND, first, second))
    note = next(call.args[0] for call in deliver.await_args_list if call.args[0].id == f"dlv_worker_{task.id}")
    assert note.origin_dlv_id == manager._meta_get(f"worker:meta:{task.id}")["origin_dlv_id"]
    assert note.facts["tsk_id"] == task.id


@pytest.mark.parametrize(("action_kind", "command"), [
    ("vault_access", VAULT_COMMAND.replace("Fixture entry", "Another entry")),
    ("vault_access", VAULT_COMMAND.replace("=service key", "=other field")),
    ("vault_access", VAULT_COMMAND.replace("PASSWORD=password", "NEW_VAR=password").replace("$PASSWORD", "$NEW_VAR")),
    ("vault_access", VAULT_COMMAND.replace("PASSWORD=password --var 'API_KEY=service key'",
                                          "'PASSWORD=service key' --var API_KEY=password")),
    ("vault_access", VAULT_COMMAND.replace("test -n", "touch")),
    ("vault_access", VAULT_COMMAND.replace("set -e; ", "id; ")),
    ("delete_data", "删除测试数据的计划"),
    ("auth_secret_change", "变更测试认证的计划"),
    ("core_code_deploy", "上线测试代码的计划"),
])
async def test_vault_grant_out_of_scope_requests_fresh_approval(
    ctx, vault_worker, spawn_vault_worker, action_kind, command,
):
    manager, run, _ = vault_worker
    task = await spawn_vault_worker(VAULT_COMMAND)
    ask, = ctx.store.asks.list(trace_id=task.trace_id)
    run.side_effect = [subsequent_vault_result(command, action_kind=action_kind)]

    await ctx.gate.answer(ask.id, "同意", None, "console")
    assert (await manager.wait_task(task.id, timeout=5)).status == "waiting_owner"
    answered, pending = ctx.store.asks.list(trace_id=task.trace_id)
    assert answered.id == ask.id and pending.status == "open"
    assert pending.change.after == command and run.await_count == 2
    assert manager.vault_runner.await_count == 1


async def test_vault_grant_does_not_transfer_to_another_task(ctx, vault_worker, spawn_vault_worker):
    manager, run, _ = vault_worker
    first = await spawn_vault_worker(VAULT_COMMAND)
    ask, = ctx.store.asks.list(trace_id=first.trace_id)
    await ctx.gate.answer(ask.id, "同意", None, "console")
    assert (await manager.wait_task(first.id, timeout=5)).status == "done"

    ctx.config.current.executors.budget.cooldown_s = 0
    second = await spawn_vault_worker(VAULT_COMMAND)
    assert second.id != first.id and second.status == "waiting_owner"
    assert manager._meta_get(f"worker:vault_grant:{second.id}") is None
    assert len(ctx.store.asks.list(trace_id=first.trace_id)) == 2 and run.await_count == 3


@pytest.mark.parametrize("command", [
    HTTPS_QUERY.replace("/health", "/status"),
    HTTPS_QUERY.replace("fixture.example", "other.example"),
    HTTPS_QUERY.replace("-fsS", "-fsS -X POST"),
    HTTPS_QUERY.replace("-q ", ""),
])
async def test_vault_https_credential_transfer_requires_bound_approval_per_query(
        ctx, vault_worker, spawn_vault_worker, command):
    manager, run, _ = vault_worker
    task = await spawn_vault_worker(HTTPS_QUERY)
    ask, = ctx.store.asks.list(trace_id=task.trace_id)
    run.side_effect = [subsequent_vault_result(command),
                       WorkerRunResult(status="done", summary="核验完成", driver="codex", model="fixture")]

    await ctx.gate.answer(ask.id, "同意", None, "console")
    task = await manager.wait_task(task.id, timeout=5)
    assert task.status == "waiting_owner"
    assert manager._meta_get(f"worker:vault_grant:{task.id}") is None
    assert run.await_count == 2
    assert manager.vault_runner.await_count == 1
    assert len(ctx.store.asks.list(trace_id=task.trace_id)) == 2


@pytest.mark.parametrize("proposal", [
    "printf missing-vault-wrapper",
    SMUGGLED_COMMAND,
    f"{VAULT_COMMAND} password=synthetic-fixture-marker",
])
async def test_invalid_vault_proposal_fails_without_ask(ctx, vault_worker, spawn_vault_worker, proposal):
    manager, run, deliver = vault_worker
    task = await spawn_vault_worker(proposal)
    assert task.status == "failed" and run.await_count == 1
    manager.vault_runner.assert_not_awaited()
    assert task.last_note == "后台提交的凭据命令未按 passbridge env 格式填写，请修正后重跑"
    assert not ctx.store.asks.list(trace_id=task.trace_id)
    assert manager._meta_get("worker:proposal:" + task.id) is None
    assert task.outputs == []
    assert any(entry.module == "G2" and entry.outcome == "blocked" and entry.summary == task.last_note
               for entry in ctx.store.journal.list(trace_id=task.trace_id))
    deliver.assert_awaited_once()
    note = deliver.await_args.args[0]
    assert note.facts["type"] == "worker_report"
    report = note.facts["task_report"]
    assert report["tsk_id"] == task.id and report["result"] == "failed" and report["summary"] == task.last_note


@pytest.mark.parametrize(("sandbox", "resume", "expected_argv"), [
    (
        "danger-full-access",
        None,
        ["codex", "exec", "--json", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox",
         "-C", "/fixture", "-m", "fixture", "-"],
    ),
    (
        "danger-full-access",
        "existing-session",
        ["codex", "exec", "--json", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox",
         "-C", "/fixture", "-m", "fixture", "resume", "existing-session", "-"],
    ),
    (
        "workspace-write",
        "existing-session",
        ["codex", "exec", "--json", "--skip-git-repo-check", "-s", "workspace-write",
         "-C", "/fixture", "-m", "fixture", "resume", "existing-session", "-"],
    ),
    (
        "read-only",
        None,
        ["codex", "exec", "--json", "--skip-git-repo-check", "-s", "read-only",
         "-C", "/fixture", "-m", "fixture", "-"],
    ),
])
def test_codex_build_argv_for_each_sandbox(sandbox, resume, expected_argv):
    argv = CodexDriver(binary="codex").build_argv(
        machine=Machine(machine="test-codex"), profile=ModelProfile(driver="codex", model="fixture"),
        cwd="/fixture", sandbox=sandbox, resume_session_id=resume,
    )
    assert argv == expected_argv


async def test_owner_tag_does_not_approve_vault_execution(ctx, vault_worker):
    from hypo_agent.schema import Delivery, Matter, PersonTag, PlaceCard, Route, Tags

    manager, run, deliver = vault_worker
    ctx.store.places.put(PlaceCard(place_key="sim_wechat:owner-direct", title="本人私聊", kind="direct",
                                   peer_person_id=ctx.owner().id))
    node = ctx.nodes.director()
    delivery = Delivery(
        id=new_id("dlv"), trace_id=new_id("bat"), node_id=node.id, events=[], expect="task",
        reply_place="sim_wechat:owner-direct", status="submitted",
        tags=Tags(person=PersonTag(person_id=ctx.owner().id, known=True, level=4),
                  from_owner=True, to_assistant=True,
                  matter=Matter(category="task", about_owner=1, needs_action=1, urgent=0),
                  owner_node=[], route=Route(action="director", node_id=node.id, reason="test")),
    )
    ctx.store.deliveries.put(delivery)
    run.return_value = WorkerRunResult(status="done", summary="已完成只读排查", driver="codex", model="fixture")
    task_id = new_id("tsk")
    await manager.spawn(node, delivery, WorkerSpawnArgs(
        title="用 example-admin 只读查询",
        brief="使用 hypo-vault env example-admin --var SUDO_PASS=password 查询",
        executor=Executor(kind="codex", mode="execute_approved"),
    ), task_id)
    task = await manager.wait_task(task_id, timeout=5)
    assert task.status == "done" and task.executor.mode == "readonly"
    assert run.await_count == 1
    assert run.await_args.kwargs["sandbox"] == "read-only"
    assert 'action_kind="vault_access"' in run.await_args.kwargs["prompt"]
    assert not ctx.store.asks.list(trace_id=task.trace_id)
    deliver.assert_awaited_once()


async def test_non_owner_execute_approved_downgrades_to_readonly_sandbox(ctx, vault_worker):
    from hypo_agent.schema import Delivery, Matter, PersonTag, Route, Tags

    manager, run, _ = vault_worker
    node = ctx.nodes.director()
    delivery = Delivery(
        id=new_id("dlv"), trace_id=new_id("bat"), node_id=node.id, events=[], expect="reply",
        reply_place="sim_qq:project-group", status="submitted",
        tags=Tags(person=PersonTag(person_id="p_other", known=True, level=1),
                  from_owner=False, to_assistant=True,
                  matter=Matter(category="task", about_owner=0, needs_action=1, urgent=0),
                  owner_node=[], route=Route(action="director", node_id=node.id, reason="test")),
    )
    ctx.store.deliveries.put(delivery)
    run.return_value = WorkerRunResult(status="done", summary="仅只读", driver="codex", model="fixture")
    task_id = new_id("tsk")
    await manager.spawn(node, delivery, WorkerSpawnArgs(
        title="越权测试", brief="尝试跳过沙箱",
        executor=Executor(kind="codex", mode="execute_approved"),
    ), task_id)
    task = await manager.wait_task(task_id, timeout=5)
    assert task.status == "done" and task.executor.mode == "readonly"
    assert run.await_args.kwargs["sandbox"] == "read-only"
    assert "只能执行只读检查" in run.await_args.kwargs["prompt"]
