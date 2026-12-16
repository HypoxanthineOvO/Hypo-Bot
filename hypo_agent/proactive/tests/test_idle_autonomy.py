import asyncio
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from hypo_agent.console.ops_events import owner_text
from hypo_agent.ops_notify import DeliveryResult, OpsNotifier
from hypo_agent.schema import OpsEventRequest, OpsEventResponse
from hypo_agent.config.models import ClassmateProjectAuditRule, IdleSchedulerConfig, IdleTaskSpec, LlmProviderConfig
from hypo_agent.config.project_paths import _is_specific_project_root
from hypo_agent.duty import Duty
from hypo_agent.proactive import branch_worker, llm
from hypo_agent.proactive.active_audit import discover_repos, run_active_audit
from hypo_agent.proactive.branch_worker import BranchResult, run_branch_worker
from hypo_agent.proactive.classmate_audit import collect_project_evidence, run_classmate_audit
from hypo_agent.proactive.idle_scheduler import (
    _validate_readonly_report, _in_quiet_hours, _notify_report, _run_codex_cli_task, evaluate_pools, match_task_pools, run_idle_scheduler,
)
from hypo_agent.proactive.repo_support import run_codex_bypass, safe_repo_path
from hypo_agent.proactive.idle_tasks_doc import parse_idle_tasks_markdown, render_idle_tasks_markdown
from hypo_agent.proactive.state import State

NIGHT = datetime(2026, 11, 30, 15, tzinfo=timezone.utc)  # 23:00 Shanghai
DAY = NIGHT + timedelta(hours=10)  # 09:00 Shanghai
CODEX = {"codex_cpa": LlmProviderConfig(kind="openai_compat", base_url="https://codex.example.test/v1")}


@pytest.fixture
def project_test_root():
    # Keep the simulated user independent of the real account owning TMPDIR.
    with TemporaryDirectory(prefix="hypo-proj-test-", dir="/tmp") as directory:
        yield Path(directory)


def readonly_cli(tmp_path, report="检查了项目，未发现异常"):
    binary = tmp_path / "codex-readonly"
    binary.write_text("""#!/bin/sh
set -eu
cat >/dev/null
while [ "$1" != --model ]; do shift; done
model=$2
[ ! -f "$(dirname "$0")/$model.broken" ] || exit 1
while [ "$1" != --output-last-message ]; do shift; done
cat > "$2" <<'REPORT'
""" + report + "\nREPORT\n")
    binary.chmod(0o700)
    return str(binary)


def git(repo, *args, date=None):
    env = None if date is None else {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
    return subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.DEVNULL,
                                   text=True, env=env).strip()


def make_repo(path, *, date="2026-11-29T12:00:00+00:00"):
    path.mkdir(parents=True)
    git(path, "init", "-b", "launch")
    git(path, "config", "user.name", "Idle Fixture")
    git(path, "config", "user.email", "fixture@example.test")
    (path / "main.py").write_text("def main():\n    return None\n")
    (path / "test_main.py").write_text("def test_main():\n    assert True\n")
    git(path, "add", "main.py", "test_main.py")
    git(path, "commit", "-m", "Initial fixture", date=date)
    return path


def task(id, **values):
    return IdleTaskSpec(**{"id": id, "title": id, "kind": "research", "prompt": "核对资料", **values})


def config_at(tmp_path, **values):
    return IdleSchedulerConfig(**{
        "enabled": True, "state_db_path": str(tmp_path / "proactive_state.db"),
        "prototype_worktree_root": str(tmp_path / "isolated"), "works_origin": "https://works.example.test",
        "propose_channel": "wechat-fixture", "propose_place": "owner", **values,
    })


class Services:
    def __init__(self, pools, *, now=NIGHT, findings=None):
        self.pools = pools
        self.now = now
        self.findings = findings or []
        self.models = {**CODEX, "fixture": LlmProviderConfig(kind="openai_compat", base_url="https://model.example.test/v1")}
        self.notifier = SimpleNamespace(deliver=AsyncMock(return_value=DeliveryResult(True, True, alerted=True)))
        self.sender = AsyncMock(return_value=True)
        self.requests = []
        self.model_calls = []

    def handle(self, request):
        self.requests.append(request.url.path)
        if request.url.path == "/api/subscriptions":
            return httpx.Response(200, json={"providers": [
                {"id": pool, "status": "ok", "windows": [
                    {"remainingPercent": 90, "resetsAt": (self.now + timedelta(hours=hours)).timestamp(),
                     **({"key": "gemini"} if pool == "antigravity" else {})},
                ]} for pool, hours in self.pools.items()
            ]})
        if request.url.path == "/api/state":
            return httpx.Response(200, json={"tasks": [{"title": "整理资料"}], "events": [], "deadlines": []})
        body = json.loads(request.content)
        self.model_calls.append(body)
        match body["model"]:
            case "audit":
                content = json.dumps({"should_record": bool(self.findings), "summary": "查到空测试", "findings": self.findings})
            case "classmate":
                content = json.dumps({"findings": self.findings, "storage_tips": []})
            case "matcher":
                content = json.dumps({"has_upcoming_heavy_use": False, "should_propose": True,
                                      "suggestions": [{"title": "资料", "suggested_action": "核对来源"}]})
            case _:
                content = "核对结束"
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    async def run(self, config, *, at=None, **kwargs):
        return await run_idle_scheduler(config, self.models, at=at or self.now, sender=self.sender,
                                        notifier=self.notifier, http_transport=httpx.MockTransport(self.handle), **kwargs)


FINDING = {"severity": "P1", "title": "测试缺少断言目标", "evidence": "test_main.py 只有 assert True",
           "impact": "主函数出错仍会通过测试", "suggested_fix": "对实际的返回值添加断言"}


@pytest.mark.parametrize(("at", "start", "end", "quiet"), [
    (NIGHT - timedelta(seconds=1), 23, 9, False), (NIGHT, 23, 9, True),
    (DAY - timedelta(seconds=1), 23, 9, True), (DAY, 23, 9, False),
    (DAY, 9, 11, True), (DAY + timedelta(hours=2), 9, 11, False),
    (DAY, None, 11, False), (DAY, 9, 9, False),
])
def test_quiet_hours_shanghai_boundaries(at, start, end, quiet):
    assert _in_quiet_hours(at, start, end) is quiet


async def test_quiet_hours_skip_only_owner_proposals(tmp_path):
    repo = make_repo(tmp_path / "project")
    (repo / "BOARD.md").write_text("# 协作板\n\n## 留言\n")
    config = config_at(tmp_path, propose_quiet_start_hour=23, propose_quiet_end_hour=9, max_tasks_per_run=2,
                       tasks=[task("manual", approval="propose", required_pools=["static"]),
                              task("oracle_bone", required_pools=["available"])],
                       pool_policies={
                           "available": {"any_time_min_remaining": 50, "model_spec": "codex_cpa/work"},
                           "audit": {"any_time_min_remaining": 50, "model_spec": "codex_cpa/audit"},
                           "static": {"any_time_min_remaining": 50, "tier": "primary", "propose_only": True},
                           "dynamic": {"near_reset_hours": 24, "near_reset_min_remaining": 30,
                                       "tier": "primary", "propose_only": True},
                           "checkin": {"tier": "primary", "use_pace_surplus": True, "mid_cycle_ask_min_slack": 10},
                       }, dynamic_propose={"enabled": True, "matcher_model": "fixture/matcher"},
                       active_audit={"enabled": True, "model": "codex_cpa/audit", "explicit_repos": [str(repo)]})
    config.prototype_codex_binary = readonly_cli(tmp_path)
    services = Services({"available": 100, "audit": 100, "static": 100, "dynamic": 20, "checkin": 72}, findings=[FINDING])

    result = await services.run(config)
    assert result["status"] == "ok"
    assert [row["task_id"] for row in result["executed"]] == ["oracle_bone"]
    assert result["proposed"] == result["dynamic_proposed"] == result["checkins"] == []
    assert result["audits"][0]["recorded_titles"] == [FINDING["title"]]
    services.sender.assert_not_awaited()
    assert "/api/state" not in services.requests
    state = State(config.state_db_path)
    assert state.idle_task_last_run("manual") is None
    assert state.idle_task_last_run("oracle_bone")["status"] == "done"
    assert [body["model"] for body in services.model_calls] == ["audit"]
    assert [call.kwargs["topic"] for call in services.notifier.deliver.await_args_list] == ["content", "content"]
    assert "## 留言\n\n- [P1]" in (repo / "BOARD.md").read_text()

    next_result = await services.run(config, at=DAY)
    assert len(next_result["proposed"]) == len(next_result["dynamic_proposed"]) == len(next_result["checkins"]) == 1
    assert not next_result["audits"] and services.sender.await_count == 3


@pytest.mark.parametrize("through_duty", [False, True])
async def test_live_clock_crosses_quiet_hours_before_all_owner_sends(tmp_path, monkeypatch, through_duty):
    before = NIGHT - timedelta(seconds=1)
    after = NIGHT + timedelta(seconds=1)
    config = config_at(tmp_path, propose_quiet_start_hour=23, propose_quiet_end_hour=9, max_tasks_per_run=3,
                       tasks=[task("work", required_pools=["work"]),
                              task("manual", approval="propose", required_pools=["static"])],
                       pool_policies={
                           "work": {"any_time_min_remaining": 50, "model_spec": "codex_cpa/work"},
                           "static": {"any_time_min_remaining": 50, "propose_only": True},
                           "dynamic": {"near_reset_hours": 24, "near_reset_min_remaining": 30, "propose_only": True},
                           "checkin": {"tier": "primary", "use_pace_surplus": True, "mid_cycle_ask_min_slack": 10},
                       }, dynamic_propose={"enabled": True, "matcher_model": "fixture/matcher"})
    config.prototype_codex_binary = readonly_cli(tmp_path)
    services = Services({"work": 100, "static": 100, "dynamic": 20, "checkin": 72}, now=before)

    def clock():
        return after if any((tmp_path / "idle-reports").glob("*.md")) else before

    transport = httpx.MockTransport(services.handle)
    if through_duty:
        calls = []
        audit_rules = [ClassmateProjectAuditRule(person_id="fixture", name="Fixture")]

        async def run_with_transport(*args, **kwargs):
            assert kwargs["classmate_audit_rules"] is audit_rules
            result = await run_idle_scheduler(*args, **kwargs, http_transport=transport)
            calls.append(result)
            return result

        monkeypatch.setattr("hypo_agent.proactive.cli.run_idle_scheduler", run_with_transport)
        monkeypatch.setattr("hypo_agent.proactive.cli.OpsNotifier", lambda **kwargs: services.notifier)
        monkeypatch.setattr("hypo_agent.duty.core_sender", lambda ctx: services.sender)
        snapshot = SimpleNamespace(gate=SimpleNamespace(dry_run=False, classmate_project_audits=audit_rules),
                                   proactive=SimpleNamespace(idle_scheduler=config, llm_providers=services.models,
                                                             pulse=SimpleNamespace(enabled=False)))
        health = {}
        ctx = SimpleNamespace(config=SimpleNamespace(current=snapshot, directory=tmp_path / "config"),
                              gate=SimpleNamespace(meta_get=health.get, meta_put=health.__setitem__),
                              store=SimpleNamespace(db_path=None), now=clock)
        duty = Duty(ctx)
        await duty.dispatch_proactive(SimpleNamespace(payload={"type": "idle_scheduler"}, bat_id="fixture"))
        await duty.proactive_jobs["idle_scheduler"]
        result, = calls
    else:
        result = await run_idle_scheduler(config, services.models, clock=clock,
                                          sender=services.sender, http_transport=transport)
    assert [call["model"] for call in services.model_calls] == ["matcher", "matcher"]
    services.sender.assert_not_awaited()
    assert result["proposed"] == result["checkins"] == result["dynamic_proposed"] == []
    state = State(config.state_db_path)
    assert state.idle_task_last_run("manual") is None
    assert state.read("SELECT * FROM idle_dynamic_proposals") == []
    assert state.read("SELECT * FROM idle_checkin_cycles") == []


@pytest.mark.parametrize("limit", [1, 2])
async def test_oracle_bone_runs_first_and_same_pool_proposal_is_suppressed(tmp_path, limit):
    path = tmp_path / "idle-tasks.md"
    path.write_text(render_idle_tasks_markdown([task("manual", approval="propose"), task("oracle_bone")]))
    config = config_at(tmp_path, max_tasks_per_run=limit, tasks_file=str(path), pool_policies={
        "spare": {"any_time_min_remaining": 50, "model_spec": "codex_cpa/work"},
        "propose_pool": {"any_time_min_remaining": 50, "propose_only": True, "priority_boost": 500},
    })
    config.prototype_codex_binary = readonly_cli(tmp_path)
    services = Services({"spare": 100}, now=DAY)
    result = await services.run(config)
    assert [row["task_id"] for row in result["executed"]] == ["oracle_bone"]
    assert not result["proposed"]
    services.sender.assert_not_awaited()

    # A higher-scoring propose-only pool cannot hide the available executable match.
    services.pools["propose_pool"] = 100
    config.state_db_path = str(tmp_path / "other-state.db")
    config.max_tasks_per_run = 1
    result = await services.run(config)
    assert [row["pool_id"] for row in result["executed"]] == ["spare"]
    services.sender.assert_not_awaited()


async def test_open_lease_runs_branch_worker_during_quiet_hours(tmp_path, monkeypatch):
    worker = AsyncMock(return_value=BranchResult("done", "# 分支报告", "idle/proto-test", "abcd"))
    monkeypatch.setattr("hypo_agent.proactive.idle_scheduler.run_branch_worker", worker)
    prototype = task("proto", kind="prototype", approval="propose", repo_path=str(tmp_path / "target"))
    config = config_at(tmp_path, tasks=[task("manual", approval="propose"), prototype], prototype_auto_branch=True,
                       propose_quiet_start_hour=23, propose_quiet_end_hour=9,
                       pool_policies={"leased": {"model_spec": "codex_cpa/branch", "propose_only": True}})
    state = State(config.state_db_path)
    state.set_quota_lease("leased", mode="open", until_at=DAY, at=NIGHT)
    services = Services({"leased": 100})
    assert (await services.run(config, dry_run=True))["executed"][0]["status"] == "planned"
    worker.assert_not_awaited()
    result = await services.run(config)
    assert result["executed"][0]["branch"] == "idle/proto-test"
    args = worker.await_args.args
    assert args[0] == prototype and args[1]["lease_mode"] == "open" and args[2:] == (config, NIGHT)
    assert worker.await_args.kwargs["providers"] == services.models
    assert state.idle_task_last_run("proto")["status"] == "done"
    assert state.idle_task_last_run("manual") is None
    services.sender.assert_not_awaited()
    assert services.notifier.deliver.await_args.kwargs["topic"] == "content"


async def test_branch_worker_prefers_compatible_pool_and_blocks_gemini(tmp_path, monkeypatch):
    worker = AsyncMock(return_value=BranchResult("done", "# 分支报告", "idle/proto-test", "abcd"))
    monkeypatch.setattr("hypo_agent.proactive.idle_scheduler.run_branch_worker", worker)
    prototype = task("proto", kind="prototype", execution_mode="branch_worker", repo_path=str(tmp_path / "target"))
    config = config_at(tmp_path, tasks=[prototype], prototype_auto_branch=True, pool_policies={
        "codex": {"any_time_min_remaining": 50, "model_spec": "codex_cpa/branch"},
        "antigravity:gemini": {"any_time_min_remaining": 50, "model_spec": "agy_acp/gemini",
                              "priority_boost": 1000},
    })
    services = Services({"codex": 100, "antigravity": 100})
    services.models["agy_acp"] = LlmProviderConfig(kind="agy_acp")
    assert (await services.run(config))["executed"][0]["pool_id"] == "codex"
    worker.assert_awaited_once()
    worker.reset_mock()
    services.pools.pop("codex")
    config.state_db_path = str(tmp_path / "gemini-state.db")
    assert not (await services.run(config))["executed"]
    worker.assert_not_awaited()
    assert not services.model_calls


@pytest.mark.parametrize("exists", [False, True])
async def test_branch_worker_preflight_failure_uses_short_backoff(tmp_path, exists):
    repo = tmp_path / "target"
    if exists:
        repo.mkdir()
    config = config_at(
        tmp_path, prototype_auto_branch=True,
        tasks=[task("proto", kind="prototype", repo_path=str(repo), cooldown_hours=168)],
        pool_policies={"codex": {"any_time_min_remaining": 50, "model_spec": "codex_cpa/branch"}},
    )
    services = Services({"codex": 100})
    for hours in (0, 2):
        result = await services.run(config, at=NIGHT + timedelta(hours=hours))
        assert result["failures"] == [f"目标路径不是 Git 仓库：{repo}" if exists else f"仓库目录不存在：{repo}"]
        assert result["executed"][0]["status"] == "failed"
    last = State(config.state_db_path).idle_task_last_run("proto")
    assert last["failed_attempts"] == 2
    assert last["next_retry_at"] == (NIGHT + timedelta(hours=4)).isoformat()


def test_prototype_metadata_round_trip():
    prototype = task("proto", kind="prototype", repo_path="~/Workspace/My Project", branch_base="refs/tags/v1",
                     approval="propose", execution_mode="branch_worker")
    tasks = [prototype, task("ordinary"), task("preview", kind="prototype", execution_mode="readonly"),
             task("review", execution_mode="classmate_audit")]
    rendered = render_idle_tasks_markdown(tasks)
    assert "- repo_path: ~/Workspace/My Project\n" in rendered
    parsed = parse_idle_tasks_markdown(rendered)
    assert not parsed.warnings and parsed.tasks == tasks


@pytest.mark.parametrize("external_commit", [False, True])
async def test_branch_worker_preserves_source_board_and_status(tmp_path, external_commit):
    repo = make_repo(tmp_path / "source")
    head = git(repo, "rev-parse", "HEAD")
    board = repo / "BOARD.md"
    board.write_bytes("# 协作板\r\n\r\n## 留言\r\n原有留言\r\n".encode())
    original_board = board.read_bytes()
    (repo / "main.py").write_text("# Existing source checkout edit\n")
    git(repo, "add", "main.py")
    original_status = git(repo, "status", "--porcelain=v1", "-z")
    config = config_at(tmp_path)
    prototype = task("proto", kind="prototype", repo_path=str(repo), branch_base=head)

    async def execute(argv, cwd, prompt, timeout):
        assert argv[:4] == ["codex", "exec", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox"]
        assert "--sandbox" not in argv
        assert argv[argv.index("--model") + 1] == "vendor/model"
        assert timeout is None and cwd.parent == Path(config.prototype_worktree_root)
        assert git(cwd, "branch", "--show-current") == "idle/proto"
        assert git(cwd, "rev-parse", "HEAD") == head
        assert (cwd / "main.py").read_text().startswith("def main")
        assert all(term in prompt for term in ("git commit", "禁止 `git push`", "core.db",
                                               "完整跑通相关单元测试", "tests_passed", "Hypo-Expression"))
        (cwd / "new.py").write_text("ready = True\n")
        if external_commit:
            git(cwd, "add", "new.py")
            git(cwd, "commit", "-m", "Isolated prototype")
            (cwd / "followup.py").write_text("followup = True\n")
        return json.dumps({"verdict": "ready_to_merge", "commit_message": "Host commit", "tests_passed": True,
                           "verification": "pytest: 1 passed, 0 failed", "failed_tests": [],
                           "merge_recommendation": "Review before merging"})

    result = await run_branch_worker(prototype, {"model_spec": "codex_cpa/vendor/model"}, config, NIGHT,
                                     providers=CODEX, runner=execute)
    assert result.status == "done" and Path(result.worktree).name == "proto"
    assert result.commit not in ("", head)
    assert git(repo, "rev-parse", result.branch) == result.commit
    assert git(repo, "log", "-1", "--format=%s", result.branch) == "Host commit"
    assert git(repo, "branch", "--show-current") == "launch" and git(repo, "rev-parse", "HEAD") == head
    assert "Existing source checkout edit" in (repo / "main.py").read_text() and not (repo / "new.py").exists()
    assert all(text in result.report for text in (result.branch, "new.py", "1 passed", "Review before merging"))
    assert list(Path(config.prototype_worktree_root).iterdir()) == [Path(result.worktree)]
    assert board.read_bytes() == original_board
    assert git(repo, "status", "--porcelain=v1", "-z") == original_status


async def test_default_worker_commits_explicit_handoff_on_only_isolated_branch(tmp_path):
    repo = make_repo(tmp_path / "source")
    binary = tmp_path / "codex-fixture"
    binary.write_text("#!/bin/sh\nset -eu\ncat >/dev/null\n"
                      "printf 'result\\n' > output.txt\n"
                      "printf '%s\\n' '{\"commit_message\":\"Add test output\",\"tests_passed\":true,"
                      "\"failed_tests\":[],\"test_commands\":[\"fixture\"],\"test_summary\":\"fixture passed\"}'\n")
    binary.chmod(0o700)
    config = config_at(tmp_path, prototype_codex_binary=str(binary))
    prototype = task("proto", kind="prototype", repo_path=str(repo))
    head = git(repo, "rev-parse", "HEAD")
    result = await run_branch_worker(prototype, {"model_spec": "codex_cpa/model"}, config, NIGHT, providers=CODEX)
    assert result.status == "done", result.failures
    assert git(repo, "show", f"{result.commit}:output.txt") == "result"
    assert git(repo, "rev-parse", "HEAD") == head and not (repo / "output.txt").exists()


async def test_branch_worker_resumes_after_source_head_advances(tmp_path):
    repo = make_repo(tmp_path / "source")
    config = config_at(tmp_path)
    prototype = task("proto", kind="prototype", repo_path=str(repo))
    chosen = {"model_spec": "codex_cpa/model"}

    async def first_pass(argv, cwd, prompt, timeout):
        (cwd / "first.py").write_text("step = 1\n")
        return json.dumps({"verdict": "in_progress", "commit_message": "First round"})

    first = await run_branch_worker(prototype, chosen, config, NIGHT, providers=CODEX, runner=first_pass)
    assert first.status == "done", first.failures
    clone = Path(first.worktree)
    assert git(repo, "rev-parse", first.branch) == first.commit

    (repo / "source.py").write_text("source_advanced = True\n")
    git(repo, "add", "source.py")
    git(repo, "commit", "-m", "Advance source HEAD")
    source_head = git(repo, "rev-parse", "HEAD")

    async def second_pass(argv, cwd, prompt, timeout):
        assert cwd == clone and git(cwd, "rev-parse", "HEAD") == first.commit
        assert git(cwd, "rev-parse", "origin/idle-base") == source_head
        assert "--ignore-user-config" in argv
        assert [argv[index + 1] for index, arg in enumerate(argv) if arg == "--disable"] == ["plugins", "hooks"]
        (cwd / "second.py").write_text("step = 2\n")
        return json.dumps({"verdict": "in_progress", "commit_message": "Second round"})

    second = await run_branch_worker(prototype, chosen, config, NIGHT + timedelta(hours=1),
                                     providers=CODEX, runner=second_pass)
    assert second.status == "done", second.failures
    assert second.branch == first.branch and second.worktree == first.worktree
    assert git(repo, "rev-parse", second.branch) == second.commit
    assert git(repo, "rev-parse", f"{second.commit}^") == first.commit
    assert git(repo, "show", f"{second.commit}:first.py") == "step = 1"
    assert git(repo, "show", f"{second.commit}:second.py") == "step = 2"
    assert git(repo, "rev-parse", "HEAD") == source_head


@pytest.mark.parametrize("location", ["untracked", "staged", "unstaged", "committed",
                                      "staged_multiline", "committed_multiline"])
async def test_branch_worker_imports_fixture_assignments(tmp_path, location):
    repo = make_repo(tmp_path / "source")
    fixture_value = "fixture-" + "synthetic-value"
    assignment = "token=\n" if location.endswith("_multiline") else "token="
    file_line = assignment + fixture_value
    config = config_at(tmp_path)
    prototype = task("proto", kind="prototype", repo_path=str(repo))
    name = "main.py" if location != "untracked" else "space path.txt"
    head = git(repo, "rev-parse", "HEAD")

    async def execute(argv, cwd, prompt, timeout):
        (cwd / name).write_text(file_line + "\n")
        if location not in {"unstaged", "untracked"}:
            git(cwd, "add", name)
        if location.startswith("committed"):
            git(cwd, "commit", "-m", "Fixture edit")
        if location.startswith("staged"):
            (cwd / "extra.py").write_text("extra = True")
        return json.dumps({"tests_passed": True, "commit_message": "Host commit",
                           "test_summary": "Test failed previously, passed on retry. " + file_line})

    result = await run_branch_worker(prototype, {"model_spec": "codex_cpa/model"}, config, NIGHT,
                                     providers=CODEX, runner=execute)
    assert result.status == "done" and result.branch == "idle/proto"
    assert git(repo, "show", f"{result.branch}:{name}") == file_line
    assert git(repo, "rev-parse", "HEAD") == head
    assert fixture_value not in result.report
    assert "passed on retry" in result.report


@pytest.mark.parametrize("action", ["delete", "append", "rename", "restore_in_later_commit"])
async def test_branch_worker_imports_commit_history_and_preserves_source_head(tmp_path, action):
    repo = make_repo(tmp_path / "source")
    path = repo / "main.py"
    sample = "token=" + "fixture-" + "synthetic-value"
    path.write_text(path.read_text() + sample + "\n")
    git(repo, "commit", "-am", "Baseline fixture")

    async def execute(argv, cwd, prompt, timeout):
        git(repo, "commit", "--allow-empty", "-m", "Concurrent source change")
        path = cwd / "main.py"
        original = path.read_text()
        if action == "delete":
            path.write_text(original.replace(sample, "# Removed fixture"))
        elif action == "append":
            path.write_text(original + "# Safe additional line\n")
        elif action == "rename":
            git(cwd, "mv", "main.py", "apikey.go")
        else:
            path.write_text(original + sample + "\n")
            git(cwd, "commit", "-am", "Temporary fixture")
            path.write_text(original)
            git(cwd, "commit", "-am", "Restore baseline")
        return json.dumps({"tests_passed": True, "commit_message": "Host commit",
                           "test_summary": "Earlier run: exit code 2. Retest passed."})

    result = await run_branch_worker(task("proto", kind="prototype", repo_path=str(repo)),
                                     {"model_spec": "codex_cpa/model"}, config_at(tmp_path), NIGHT,
                                     providers=CODEX, runner=execute)
    assert Path(result.worktree).name == "proto"
    assert result.status == "done" and result.branch == "idle/proto"
    assert git(repo, "log", "-1", "--format=%s") == "Concurrent source change"
    assert sample not in result.report


@pytest.mark.parametrize("name", [".env", ".env.local", "../x", "/x", ".git/config", "pw.kdbx", "x.sqlite", "x.sqlite3",
                                  ".env.deploy.local", ".env.stage", ".env.dev", "tls/host.pem", "tls/host.key", "tls/host.p12", "host.pfx", "id_rsa.pub",
                                  "local.sqlite-wal", "core.db", "credentials.json", "secrets.yaml", "data-real/a.py"])
def test_credential_paths_are_excluded(name):
    assert not safe_repo_path(name)


@pytest.mark.parametrize("name", ["apikey.go", "tokenizer.py", "keyboard.ts", "secret_scan.py",
                                  ".env.example", ".env.sample", ".env.qa.template", ".env.test.example",
                                  "tests/credentials_fixture.py", "tests/schema.sqlite.sql"])
def test_source_paths_are_allowed(name):
    assert safe_repo_path(name)


async def test_branch_worker_fetches_only_the_verified_branch(tmp_path):
    repo = make_repo(tmp_path / "source")
    prototype = task("proto", kind="prototype", repo_path=str(repo))
    assignment = "token=" + "fixture-" + "unrelated-value" + "\n"

    async def execute(argv, cwd, prompt, timeout):
        current = git(cwd, "branch", "--show-current")
        git(cwd, "switch", "-c", "unrelated")
        (cwd / "output.txt").write_text(assignment)
        git(cwd, "add", "output.txt")
        git(cwd, "commit", "-m", "Unrelated fixture")
        git(cwd, "tag", "unrelated-tag")
        git(cwd, "switch", current)
        (cwd / "output.txt").write_text("clean output\n")
        return json.dumps({"tests_passed": True, "commit_message": "Add verified output"})

    result = await run_branch_worker(prototype, {"model_spec": "codex_cpa/model"}, config_at(tmp_path), NIGHT,
                                     providers=CODEX, runner=execute)
    assert result.status == "done" and git(repo, "show", f"{result.commit}:output.txt") == "clean output"
    assert not git(repo, "branch", "--list", "unrelated") and not git(repo, "tag", "--list", "unrelated-tag")
    blob = subprocess.check_output(["git", "hash-object", "--stdin"], input=assignment.encode()).strip()
    assert subprocess.run(["git", "-C", str(repo), "cat-file", "-e", blob.decode()],
                          stderr=subprocess.DEVNULL).returncode != 0


@pytest.mark.parametrize(("handoff", "failure", "external_commit"), [
    ({"tests_passed": False, "test_summary": "fixture reported failure"}, "存在未通过的测试", True),
    ({"tests_passed": True, "failed_tests": ["test_fixture"]}, "存在未通过的测试", False),
    ({"tests_passed": "true"}, "缺少通过测试的结果", False),
    ({}, "缺少通过测试的结果", False),
])
async def test_branch_worker_requires_verified_tests_and_preserves_failures(tmp_path, handoff, failure, external_commit):
    repo = make_repo(tmp_path / "source")
    head = git(repo, "rev-parse", "HEAD")
    prototype = task("proto", kind="prototype", repo_path=str(repo))

    async def execute(argv, cwd, prompt, timeout):
        (cwd / "new.py").write_text("fixture = True\n")
        if external_commit:
            git(cwd, "add", "new.py")
            git(cwd, "commit", "-m", "External fixture edit")
        return json.dumps({"verdict": " ready_to_merge ", "commit_message": "Host commit", **handoff})

    result = await run_branch_worker(prototype, {"model_spec": "codex_cpa/model"}, config_at(tmp_path), NIGHT,
                                     providers=CODEX, runner=execute)
    assert result.status == "failed" and failure in result.failures[0]
    assert git(repo, "rev-parse", "HEAD") == head and result.branch == "idle/proto"
    assert git(repo, "rev-parse", result.branch) == result.commit
    assert (Path(result.worktree) / "new.py").read_text() == "fixture = True\n"
    assert handoff.get("test_summary", "") in result.report



async def test_audit_discovery_cooldown_atomic_notes_and_archive_deduplication(tmp_path):
    workspace = tmp_path / "workspace"
    repo = make_repo(workspace / "latest")
    older = make_repo(workspace / "older", date="2026-11-28T12:00:00+00:00")
    make_repo(workspace / "project-backup", date="2026-11-30T12:00:00+00:00")
    nested = make_repo(workspace / ".worktrees" / "isolated", date="2026-11-30T12:00:00+00:00")
    bare = workspace / "bare"
    bare.mkdir()
    git(bare, "init", "--bare")
    board = repo / "BOARD.md"
    board.write_text("# 自定义协作板\n\n## 正在改\n负责人的改动\n\n## 留言\n原有留言\n\n## 作业\n保留其他栏目\n")
    board.chmod(0o640)
    (repo / "STATUS.md").write_text("# 状态\n先核对测试覆盖\n")
    (repo / "main.py").write_text("# changed\ndef main():\n    return 1\n")
    for name in (".env.local", "secret_inputs.py", "service-token.py", "signing_key.py", "prod.db"):
        (repo / name).write_text("excluded fixture text")
    (repo / "external.py").symlink_to(repo / "secret_inputs.py")

    config = config_at(tmp_path, pool_policies={"spare": {"any_time_min_remaining": 50, "model_spec": "fixture/work"}},
                       active_audit={"enabled": True, "model": "fixture/audit", "scan_roots": [str(workspace)],
                                     "explicit_repos": [str(repo), str(nested), str(bare)]})
    assert discover_repos(config.active_audit, last_audits={}, now=NIGHT) == [repo]
    services = Services({"spare": 100}, findings=[FINDING, FINDING])
    preview = await services.run(config, dry_run=True)
    assert preview["audits"][0]["status"] == "planned" and not services.model_calls
    assert not Path(config.state_db_path).exists()

    result = await services.run(config)
    assert result["audits"][0]["recorded_titles"] == [FINDING["title"]]
    updated = board.read_text()
    assert "原有留言\n\n- [P1]" in updated and updated.index(FINDING["title"]) < updated.index("## 作业")
    assert "负责人的改动" in updated and "保留其他栏目" in updated and board.stat().st_mode & 0o777 == 0o640
    assert updated.count(FINDING["title"]) == 1
    call, = services.model_calls
    evidence = call["messages"][1]["content"]
    assert all(text in evidence for text in ("Initial fixture", "assert True", "先核对测试覆盖", "+    return 1"))
    assert all(name in evidence for name in ("secret_inputs.py", "service-token.py", "signing_key.py"))
    assert all(name not in evidence for name in (".env.local", "prod.db"))
    assert "Do not use tools, sugarcoat, or invent praise" in call["messages"][0]["content"]
    state = State(config.state_db_path)
    assert state.read("SELECT repo_path,status FROM idle_repo_audits") == [(str(repo), "recorded")]
    assert discover_repos(config.active_audit, last_audits=state.idle_repo_audit_times(), now=DAY) == [older]
    assert services.notifier.deliver.await_args.kwargs["topic"] == "content"
    report = services.notifier.deliver.await_args.kwargs["plain_text"]
    assert all(term in report for term in ("[P1]", "test_main.py", FINDING["impact"], FINDING["suggested_fix"], str(board)))

    config.active_audit.scan_roots = []
    config.active_audit.explicit_repos = [str(repo)]
    assert not (await services.run(config, at=DAY))["audits"]
    assert len(services.model_calls) == 1
    assert (await services.run(config, at=NIGHT + timedelta(hours=72)))["audits"][0]["status"] == "reviewed"
    assert board.read_text() == updated and len(services.model_calls) == 2
    services.notifier.deliver.assert_awaited_once()
    services.sender.assert_not_awaited()


@pytest.mark.parametrize("codex_state", ["reserved", "handled", "missing"])
async def test_active_audit_does_not_borrow_quota_from_unrelated_pool(tmp_path, codex_state):
    repo = make_repo(tmp_path / "project")
    config = config_at(tmp_path, pool_policies={
        "codex": {"any_time_min_remaining": 50, "model_spec": "codex_cpa/work"},
        "glm": {"any_time_min_remaining": 50, "model_spec": "fixture/glm"},
    }, active_audit={"enabled": True, "model": "codex_cpa/audit", "explicit_repos": [str(repo)]})
    config.prototype_codex_binary = readonly_cli(tmp_path)
    services = Services({"glm": 100, **({} if codex_state == "missing" else {"codex": 100})}, findings=[FINDING])
    if codex_state == "reserved":
        State(config.state_db_path).set_quota_lease("codex", mode="reserved", until_at=DAY, at=NIGHT)
    if codex_state == "handled":
        config.tasks = [task("work", required_pools=["codex"])]
    result = await services.run(config)
    assert result["audits"] == [] and not (repo / "BOARD.md").exists()
    assert not services.model_calls
    assert bool(result["executed"]) == (codex_state == "handled")


@pytest.mark.parametrize("path", ["/", "/home", "/home/researcher", "/Users/researcher"])
def test_project_validator_rejects_broad_home_paths(path):
    assert not _is_specific_project_root(path, "researcher")
    assert _is_specific_project_root("/home/researcher/lab", "researcher")


@pytest.mark.parametrize("hidden", [".worktrees", ".ssh"])
def test_project_validator_rejects_hidden_ancestors(hidden):
    assert not _is_specific_project_root(f"/home/researcher/{hidden}/lab", "researcher")


async def test_classmate_audit_skips_bare_home_and_only_collects_the_registered_lab(project_test_root):
    home = project_test_root / "home" / "researcher"
    lab, hobbies = home / "lab", home / "hobbies"
    lab.mkdir(parents=True)
    hobbies.mkdir()
    (lab / "metric.py").write_text("metric = 1\n")
    (hobbies / "garden.py").write_text("plant = 'flower'\n")
    rule = ClassmateProjectAuditRule(person_id="fixture", name="研究成员", linux_user=home.name,
                                     project_roots=[str(lab)])
    projects = collect_project_evidence([rule])
    assert len(projects) == 1 and projects[0]["files"] == {"metric.py": "metric = 1\n"}

    for roots in ([str(home)], []):
        rule.project_roots = roots
        assert collect_project_evidence([rule]) == []
        result = await run_classmate_audit([rule], "unused", {})
        assert result.status == "skipped" and "研究成员：未登记具体科研项目子目录，已跳过" in result.report


@pytest.mark.parametrize("readable", [True, False])
async def test_classmate_audit_sends_only_bounded_authorized_evidence(tmp_path, project_test_root, readable):
    repo = project_test_root / "project"
    repo.mkdir()
    excluded = project_test_root / "outside"
    excluded.mkdir()
    (excluded / "app.py").write_text("outside_unrelated = 1")
    (repo / "alternate.py").symlink_to(excluded / "app.py")
    (repo / "alternate").symlink_to(excluded, target_is_directory=True)
    for name in (".ssh/config.py", ".gnupg/settings.py", ".config/settings.py", "chat/app.py", "secret_setup.py",
                 "service_key.py", "service_token.py", ".env"):
        path = repo / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("excluded_fixture = True")
    (repo / "binary.py").write_bytes(b"binary_fixture\0")
    (repo / "oversize.py").write_text("oversize_fixture " * 600)
    (repo / "configuration.py").write_text("token = 'fixture-" + "synthetic-value'\n")
    (repo / "datasets").mkdir()
    with (repo / "datasets" / "large-data.bin").open("wb") as asset:
        asset.truncate(128 * 1024 * 1024)
    if readable:
        (repo / "app.py").write_text("def psnr():\n    return 0\n")
    config = config_at(tmp_path, tasks=[task("classmate_project_bug_audit", kind="deep_dive")], pool_policies={
        "codex": {"any_time_min_remaining": 50, "model_spec": "codex_cpa/classmate"},
        "glm": {"any_time_min_remaining": 50, "model_spec": "zcode/classmate", "priority_boost": 1000},
    })
    services = Services({"codex": 100, "glm": 100})
    services.models["zcode"] = LlmProviderConfig(kind="zcode_cli")
    services.findings = [{"severity": "P0", "project": "1/project", "path": "app.py", "evidence": "返回固定指标",
                          "impact": "整体指标无法比较", "suggested_fix": "从误差计算"}]
    rules = [ClassmateProjectAuditRule(person_id="authorized", name="Fixture", project_roots=[str(repo)]),
             ClassmateProjectAuditRule(person_id="outside", name="Excluded", project_roots=[str(excluded)],
                                       allow_idle_scan=False)]
    result = await services.run(config, classmate_audit_rules=rules)
    entry, = result["executed"]
    assert entry["pool_id"] == "codex" and entry["execution_mode"] == "classmate_audit"
    state = State(config.state_db_path)
    assert state.idle_task_last_run("classmate_project_bug_audit")["status"] == entry["status"]
    services.notifier.deliver.assert_awaited_once()
    if not readable:
        assert entry["status"] == "skipped" and entry["reason"] == "no_readable_project_evidence"
        during_cooldown = await services.run(config, at=NIGHT + timedelta(hours=1), classmate_audit_rules=rules)
        assert not during_cooldown["executed"]
        after_cooldown = await services.run(config, at=NIGHT + timedelta(hours=72), classmate_audit_rules=rules)
        assert after_cooldown["executed"][0]["status"] == "skipped"
        services.notifier.deliver.assert_awaited_once()
        assert not services.model_calls
        return
    assert entry["status"] == "done"
    call, = services.model_calls
    assert call["model"] == "classmate" and call["response_format"]["type"] == "json_object"
    payload = json.loads(call["messages"][1]["content"])
    assert payload == [{"project": "1/project", "files": {"app.py": "def psnr():\n    return 0\n"},
                        "large_directories": {"datasets": 128 * 1024 * 1024}}]
    assert "[P0]" in services.notifier.deliver.await_args.kwargs["plain_text"]
    rules[0].project_roots.append(str(project_test_root / "missing"))
    partial = await services.run(config, at=NIGHT + timedelta(hours=72), classmate_audit_rules=rules)
    assert partial["status"] == partial["executed"][0]["status"] == "partial"
    assert not (await services.run(config, at=NIGHT + timedelta(hours=76), classmate_audit_rules=rules))["executed"]


async def test_idle_model_failover_and_task_backoff(tmp_path):
    config = config_at(
        tmp_path, tasks=[task("first", required_pools=["exampleprovider-go", "codex"], cooldown_hours=168),
                         task("second", required_pools=["spare"])],
        pool_policies={
            "exampleprovider-go": {"any_time_min_remaining": 50, "model_spec": "codex_cpa/exampleprovider", "priority_boost": 100},
            "codex": {"any_time_min_remaining": 50, "model_spec": "codex_cpa/codex"},
            "spare": {"any_time_min_remaining": 50, "model_spec": "codex_cpa/spare"},
        },
    )
    config.prototype_codex_binary = readonly_cli(tmp_path)
    services = Services({"exampleprovider-go": 100, "codex": 100, "spare": 100})
    (tmp_path / "exampleprovider.broken").touch()

    result = await services.run(config)
    assert [row["pool_id"] for row in result["pool_failures"]] == ["exampleprovider-go"]
    assert result["executed"][0]["pool_id"] == "codex" and result["status"] == "ok"

    config.state_db_path = str(tmp_path / "retry.db")
    (tmp_path / "codex.broken").touch()
    result = await services.run(config)
    assert [(row["task_id"], row["status"]) for row in result["executed"]] == [("first", "failed"), ("second", "done")]
    state = State(config.state_db_path)
    assert state.idle_task_last_run("first")["failed_attempts"] == 1
    assert not (await services.run(config, at=NIGHT + timedelta(minutes=59)))["executed"]
    await services.run(config, at=NIGHT + timedelta(hours=1))
    last = state.idle_task_last_run("first")
    assert last["failed_attempts"] == 2
    assert last["next_retry_at"] == (NIGHT + timedelta(hours=3)).isoformat()
    (tmp_path / "codex.broken").rename(tmp_path / "codex.recovered")
    await services.run(config, at=NIGHT + timedelta(hours=3))
    assert state.idle_task_last_run("first")["status"] == "done"


async def test_idle_proposals_have_separate_dedup_window_and_do_not_block_work(tmp_path):
    manual = task("proposed_task", approval="propose", required_pools=["pool"], cooldown_hours=168)
    config = config_at(tmp_path, tasks=[manual],
                       pool_policies={"pool": {"any_time_min_remaining": 50, "model_spec": "codex_cpa/work"}})
    config.prototype_codex_binary = readonly_cli(tmp_path)
    services = Services({"pool": 100})
    assert (await services.run(config))["proposed"]
    assert not (await services.run(config, at=NIGHT + timedelta(hours=24)))["proposed"]
    assert (await services.run(config, at=NIGHT + timedelta(hours=36)))["proposed"]
    config.tasks[0].approval = "auto"
    assert (await services.run(config, at=NIGHT + timedelta(hours=37)))["executed"][0]["status"] == "done"


def test_pool_matching_uses_stale_reset_capacity_and_downranks_low_slack(tmp_path):
    config = config_at(tmp_path, pool_policies={
        "fresh": {"any_time_min_remaining": 50, "tier": "primary", "use_pace_surplus": True, "short_window_key": "5h"},
        "reset": {"any_time_min_remaining": 50},
        "stale": {"any_time_min_remaining": 50},
    })
    past, future = NIGHT.timestamp() - 30, (NIGHT + timedelta(days=7)).timestamp()
    states = evaluate_pools({"providers": [
        {"id": "fresh", "status": "ok", "windows": [
            {"key": "5h", "remainingPercent": None}, {"key": "7d", "remainingPercent": 70, "resetsAt": future},
        ]},
        {"id": "reset", "status": "ok", "stale": True,
         "windows": [{"remainingPercent": 0, "resetsAt": past}]},
        {"id": "stale", "status": "ok", "stale": True,
         "windows": [{"remainingPercent": 95, "resetsAt": future}]},
    ]}, config, now=NIGHT)
    assert set(states) == {"fresh", "reset"}
    assert states["fresh"]["triggered"] and states["fresh"]["pace_slack"] < 0
    assert not states["fresh"]["short_window_blocked"]
    assert states["reset"]["remaining"] == 50
    assert [row["pool_id"] for row in match_task_pools(task("t", required_pools=["fresh", "reset"]), states)] == [
        "reset", "fresh",
    ]


async def test_branch_worker_imports_commit_on_worker_timeout(tmp_path):
    repo = make_repo(tmp_path / "source")

    async def execute(argv, cwd, prompt, timeout):
        (cwd / "main.py").write_text("# saved before timeout\n")
        git(cwd, "commit", "-am", "Saved progress")
        raise TimeoutError

    result = await run_branch_worker(task("proto", kind="prototype", repo_path=str(repo)),
                                     {"model_spec": "codex_cpa/model"}, config_at(tmp_path), NIGHT,
                                     providers=CODEX, runner=execute)
    assert "执行器报告超时" in result.failures[0] and result.status == "failed"
    assert git(repo, "show", "idle/proto:main.py") == "# saved before timeout"
    assert git(Path(result.worktree), "show", "HEAD:main.py") == "# saved before timeout"


async def test_scheduler_records_and_reports_cancelled_prototype(tmp_path, monkeypatch):
    repo = make_repo(tmp_path / "source")
    committed = asyncio.Event()

    async def execute(argv, cwd, prompt, timeout, *, env):
        assert timeout is None
        (cwd / "main.py").write_text("# saved before shutdown\n")
        git(cwd, "commit", "-am", "Saved progress")
        committed.set()
        await asyncio.Future()

    monkeypatch.setattr("hypo_agent.proactive.repo_support.run_codex_bypass", execute)
    config = config_at(
        tmp_path, tasks=[task("proto", kind="prototype", repo_path=str(repo))], prototype_auto_branch=True,
        pool_policies={"codex": {"any_time_min_remaining": 50, "model_spec": "codex_cpa/branch"}},
    )
    services = Services({"codex": 100})
    run = asyncio.create_task(services.run(config))
    await asyncio.wait_for(committed.wait(), timeout=5)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    branch = "idle/proto"
    clone = Path(config.prototype_worktree_root) / "proto"
    assert git(repo, "show", f"{branch}:main.py") == "# saved before shutdown"
    assert git(clone, "show", f"{branch}:main.py") == "# saved before shutdown"
    assert State(config.state_db_path).idle_task_last_run("proto")["status"] == "failed"
    assert branch in services.notifier.deliver.await_args.kwargs["plain_text"]


async def test_active_text_audit_excludes_status_and_board(tmp_path):
    repo = make_repo(tmp_path / "repo")
    (repo / "STATUS.md").write_text(f"# 待办\n\n- [ ] {FINDING['title']}\n")
    (repo / "BOARD.md").write_text("# 留言\n\n- [P1] **练习入口会跳过校验**（闲时审计）\n")
    services = Services({"spare": 100}, findings=[
        FINDING, {**FINDING, "title": "练习入口会跳过校验"},
    ])
    config = config_at(tmp_path, active_audit={"enabled": True, "model": "fixture/audit", "explicit_repos": [str(repo)]},
                       pool_policies={"spare": {"any_time_min_remaining": 50, "model_spec": "fixture/work"}})

    result = await services.run(config)
    assert result["audits"][0]["recorded_titles"] == []
    assert result["audits"][0]["status"] == "reviewed"
    services.notifier.deliver.assert_not_awaited()


async def test_active_audit_does_not_create_board_md_when_absent(tmp_path):
    repo = make_repo(tmp_path / "no-board")
    services = Services({"spare": 100}, findings=[FINDING])
    config = config_at(tmp_path, active_audit={"enabled": True, "model": "fixture/audit", "explicit_repos": [str(repo)]},
                       pool_policies={"spare": {"any_time_min_remaining": 50, "model_spec": "fixture/work"}})

    result = await services.run(config)
    assert result["audits"][0]["status"] == "reviewed"
    assert result["audits"][0]["recorded_titles"] == []
    assert not (repo / "BOARD.md").exists()
    services.notifier.deliver.assert_awaited_once()
    assert FINDING["title"] in services.notifier.deliver.await_args.kwargs["plain_text"]


async def test_active_audit_can_use_an_explicit_quota_pool_for_the_override_model(tmp_path):
    repo = make_repo(tmp_path / "repo")
    (repo / "BOARD.md").write_text("# 协作板\n\n## 留言\n")
    services = Services({"codex": 100, "exampleprovider-glm": 100, "exampleprovider-go": 100}, findings=[FINDING])
    services.models["exampleprovider"] = services.models["fixture"]
    config = config_at(tmp_path, active_audit={"enabled": True, "model": "exampleprovider/audit", "pool_id": "codex",
                                              "explicit_repos": [str(repo)]}, pool_policies={
        "codex": {"any_time_min_remaining": 50, "model_spec": "codex_cpa/work"},
        "exampleprovider-glm": {"any_time_min_remaining": 50, "model_spec": "exampleprovider/glm"},
        "exampleprovider-go": {"any_time_min_remaining": 50, "model_spec": "exampleprovider/flash"},
    })
    State(config.state_db_path).set_quota_lease("codex", mode="reserved", until_at=DAY, at=NIGHT)
    assert not (await services.run(config))["audits"]
    assert not services.model_calls
    result = await services.run(config, at=DAY + timedelta(minutes=1))
    assert result["audits"][0]["status"] == "recorded"
    assert [call["model"] for call in services.model_calls] == ["audit"]


@pytest.mark.parametrize("outcome", ["fixed", "secret", "unsafe_path", "invalid", "exit", "timeout"])
async def test_active_coding_audit_imports_verified_fix_or_exposes_failure(tmp_path, outcome):
    repo = make_repo(tmp_path / "audit.target")
    (repo / "BOARD.md").write_text("# 协作板\n\n## 留言\n")
    binary = tmp_path / "codex-fixture"
    head = git(repo, "rev-parse", "HEAD")
    reply = {
        "should_record": True, "summary": "已核实主函数返回值", "fixed_branch_ready": True,
        "fix_summary": "修复主函数的空返回", "verification": "直接调用 main，1 项通过",
        "merge_recommendation": "建议合并",
        "findings": [{**FINDING, "location": "main.py:2", "fixed": True}],
    }
    replacement = "def main():\n    return 1\n"
    fixture_value = "fixture-" + "synthetic-value"
    binary.write_text(
        "#!/bin/sh\nset -eu\n"
        '[ "$1" = exec ] && [ "$2" = --skip-git-repo-check ] && '
        '[ "$3" = --dangerously-bypass-approvals-and-sandbox ]\n'
        'grep -q STATUS.md\n'
        + ({"invalid": "printf 'incomplete output\\n'; exit 0\n", "exit": "echo 'actual CLI error' >&2; exit 9\n",
            "timeout": "exec sleep 10\n"}.get(outcome, ""))
        + ("cat > main.py <<'FIX'\n" + replacement + "FIX\n")
        + (f"printf '%s\\n' 'token={fixture_value}' > credentials.py\n"
           "git add credentials.py\ngit commit -qm 'Accidental secret'\ngit rm -q credentials.py\n"
           if outcome == "secret" else "")
        + "python3 -B -c 'from main import main; assert main() == 1'\n"
        + ("touch session.db && git add session.db\n" if outcome == "unsafe_path" else "")
        + "git add main.py\ngit commit -qm 'Fix return value'\n"
        + f"cat <<'VERDICT'\n{json.dumps(reply, ensure_ascii=False)}\nVERDICT\n"
    )
    binary.chmod(0o700)
    config = config_at(tmp_path, active_audit={"explicit_repos": [str(repo)]})
    results = await run_active_audit(config.active_audit, "codex_cpa/audit", CODEX,
                                     state=State(config.state_db_path), now=NIGHT, dry_run=False,
                                     codex_binary=str(binary), worktree_root=config.prototype_worktree_root, timeout_s=1)
    audit, = results
    branch = "idle/audit-audit.target"
    assert git(repo, "rev-parse", "HEAD") == head
    assert git(Path(config.prototype_worktree_root) / "audit-audit.target", "branch", "--show-current") == branch
    if outcome in {"fixed", "secret"}:
        assert audit.status == "recorded"
        assert all(term in audit.report for term in (branch, "main.py:2", "1 项通过", "建议合并", str(repo / "BOARD.md")))
        assert git(repo, "show", f"{branch}:main.py") == replacement.strip()
    else:
        assert audit.status == "failed"
        assert git(repo, "branch", "--list", branch) == ""
        assert fixture_value not in audit.report
        expected = {"unsafe_path": "session.db", "invalid": "解析失败", "exit": "actual CLI error", "timeout": "超过 1 秒"}
        assert expected[outcome] in audit.failure and expected[outcome] in audit.report


def test_classmate_snapshot_follows_registered_symlink_through_search_only_parent(project_test_root):
    parent = project_test_root / "peer"
    project = project_test_root / "scratch" / "metric"
    parent.mkdir()
    project.mkdir(parents=True)
    (project / "metric.py").write_text("metric = 1\n")
    link = parent / "metric"
    link.symlink_to(project, target_is_directory=True)
    parent.chmod(0o111)
    try:
        rule = ClassmateProjectAuditRule(person_id="fixture", name="研究成员", project_roots=[str(link)])
        evidence, = collect_project_evidence([rule])
        assert evidence["files"] == {"metric.py": "metric = 1\n"}
    finally:
        parent.chmod(0o700)


@pytest.mark.parametrize(("has_bug", "errors"), [(True, []), (False, []), (True, ["remote unreadable"]),
                                                    (False, ["remote unreadable"])])
async def test_classmate_coding_audit_reports_only_verified_project_findings(tmp_path, monkeypatch, has_bug, errors):
    host = "lab-node" if errors and not has_bug else "fixture-host"
    monkeypatch.setattr("hypo_agent.proactive.classmate_audit.socket.gethostname", lambda: host + ".example")
    local = [host, host + "-ops", host + "-personal", "local", "localhost"]
    root = tmp_path / "lab"
    root.mkdir()
    (root / "metric.py").write_text("def metric(x): return 0\n")
    binary = tmp_path / "codex-fixture"
    verdict = {
        "status": ("failed" if has_bug else "partial") if errors else "done" if has_bug else "skipped",
        "findings": [{"severity": "P1", "project": str(root), "machine": "fixture-host-ops", "path": "metric.py", "line": 1,
                      "evidence": "对任意输入都返回零", "impact": "实验无法区分", "suggested_fix": "按样本计算"}] if has_bug else [],
        "errors": errors,
    }
    binary.write_text(
        "#!/bin/sh\nset -eu\n"
        'prompt=$(cat)\n'
        'printf "%s" "$prompt" | grep -Fq "禁止对本机别名执行 ssh"\n'
        f"""printf "%s" "$prompt" | grep -Fq '"local_machines": {json.dumps(local)}'\n"""
        'printf "%s" "$prompt" | grep -Fq "仅在登记的机器及项目根目录内读取有关代码和配置"\n'
        'printf "%s" "$prompt" | grep -q "仅通过部署方授权的凭据来源注入子进程"\n'
        'printf "%s" "$prompt" | grep -Fq "禁止打印凭据或将凭据写入命令参数、日志或报告"\n'
        'if printf "%s" "$prompt" | grep -q "out-of-scope-name"; then exit 6; fi\n'
        f"cat <<'VERDICT'\n{json.dumps(verdict, ensure_ascii=False)}\nVERDICT\n"
    )
    binary.chmod(0o700)
    rules = [ClassmateProjectAuditRule(person_id="peer", name="同门", project_roots=[str(root)],
                                        machines=[*local, "lab", "lab-ops", "remote"]),
             ClassmateProjectAuditRule(person_id="excluded", name="out-of-scope-name", allow_idle_scan=False)]
    result = await run_classmate_audit(rules, "codex_cpa/audit", CODEX, codex_binary=str(binary),
                                       worktree_root=tmp_path / "audit", timeout_s=3)
    if has_bug:
        assert result.status == ("partial" if errors else "done")
        assert all(error in result.report for error in errors)
        assert all(term in result.report for term in ("[P1]", "同门", "metric.py:1", "实验无法区分", "按样本计算"))
    elif errors:
        assert result.status == "failed" and errors[0] in result.report
    else:
        assert result.status == "skipped" and not result.report
    assert (root / "metric.py").read_text() == "def metric(x): return 0\n"


async def test_readonly_codex_exposes_partial_report_without_provider_key(tmp_path, monkeypatch):
    binary = tmp_path / "codex-fixture"
    binary.write_text("""#!/usr/bin/env python3
import os, pathlib, sys
args = sys.argv
assert "--dangerously-bypass-approvals-and-sandbox" in args
assert "--sandbox" not in args
assert 'model_providers.exampleprovider.wire_api="responses"' in args
assert "shell_environment_policy.exclude" in " ".join(args)
prompt = sys.stdin.read()
assert all(term in prompt for term in ("无人请求的他人资料审查保持只读", "安全可逆范围内直接修复", "passbridge env", "Hypo-Expression"))
path = pathlib.Path(args[args.index("--output-last-message") + 1])
key = os.environ["HYPO_IDLE_CODEX_API_KEY"]
path.write_text("完成部分核查 " + key)
print("fixture CLI stopped " + key, file=sys.stderr)
sys.exit(7)
""")
    binary.chmod(0o700)
    fixture_key = "value-only-known-by-parent"
    monkeypatch.setenv("FIXTURE_IDLE_API_AUTH", fixture_key)
    monkeypatch.setattr("hypo_agent.proactive.idle_scheduler._IDLE_REPORTS_DIR", tmp_path / "reports")
    config = config_at(tmp_path, prototype_codex_binary=str(binary))
    report, path, diagnostic = await _run_codex_cli_task(
        task("readonly", repo_path=str(tmp_path)), {"model_spec": "exampleprovider/gpt-fixture"}, config, NIGHT,
        providers={"exampleprovider": LlmProviderConfig(kind="openai_compat", binary="codex", base_url="https://fixture.example.test/v1",
                                              api_key_env="FIXTURE_IDLE_API_AUTH")},
    )
    assert "完成部分核查" in report and "fixture CLI stopped" in diagnostic
    assert all(fixture_key not in value for value in (report, diagnostic, Path(path).read_text()))


async def test_idle_codex_optional_timeout(tmp_path):
    assert IdleSchedulerConfig().prototype_timeout_s is None
    assert IdleSchedulerConfig(prototype_timeout_s=7201).prototype_timeout_s == 7201
    timeout = IdleSchedulerConfig(prototype_timeout_s=None).prototype_timeout_s
    assert await run_codex_bypass(["cat"], tmp_path, "check", timeout) == "check"


@pytest.mark.parametrize(("idle_timeout", "provider_options", "expected"), [
    (None, {}, None), (7201, {}, 7201), (None, {"timeout_s": 300}, 300), (7201, {"timeout_s": 60}, 60),
])
async def test_zcode_research_inherits_idle_timeout(tmp_path, monkeypatch, idle_timeout, provider_options, expected):
    binary = tmp_path / "zcode"
    binary.write_text("""#!/bin/sh
echo '{"response":"completed"}'
""")
    binary.chmod(0o700)
    config = config_at(tmp_path, tasks=[task("research", required_pools=["glm"])],
                       prototype_timeout_s=idle_timeout,
                       pool_policies={"glm": {"any_time_min_remaining": 50, "model_spec": "zcode/research"}})
    services = Services({"glm": 100})
    services.models["zcode"] = LlmProviderConfig(kind="zcode_cli", binary=str(binary), **provider_options)
    clock = SimpleNamespace(**vars(asyncio))
    clock.timeout = Mock(wraps=asyncio.timeout)
    monkeypatch.setattr(llm, "asyncio", clock)
    result = await services.run(config)
    assert result["executed"][0]["status"] == "done"
    if expected is None:
        clock.timeout.assert_not_called()
    else:
        clock.timeout.assert_called_once_with(expected)

    clock.timeout.reset_mock()
    await llm.invoke_model("zcode/short", services.models, "system", "user")
    clock.timeout.assert_called_once_with(provider_options.get("timeout_s", 60))


async def test_idle_report_accepts_archive_only():
    notifier = SimpleNamespace(deliver=AsyncMock(return_value=DeliveryResult(False, True, tg_required=False)))
    assert await _notify_report(notifier, topic="idle", text="巡检完成", key="archive")


async def test_branch_preserves_wrong_directory_and_skips_unsafe_staging(tmp_path):
    repo = make_repo(tmp_path / "repo")
    config = config_at(tmp_path)
    prototype = task("proto", kind="prototype", repo_path=str(repo))

    async def execute(argv, cwd, prompt, timeout):
        (cwd / ".env.example").write_text("placeholder")
        git(cwd, "add", ".env.example")
        git(cwd, "commit", "-m", "Add example")
        (cwd / ".env.local").write_text("private fixture")
        return json.dumps({"verdict": "in_progress"})

    result = await run_branch_worker(prototype, {"model_spec": "codex_cpa/model"}, config, NIGHT,
                                     providers=CODEX, runner=execute)
    assert result.status == "failed" and "未自动提交" in result.failures[0]
    assert git(repo, "show", "idle/proto:.env.example") == "placeholder"
    clone = Path(result.worktree)
    assert git(clone, "status", "--porcelain") == "?? .env.local"
    git(clone, "switch", "-c", "other")
    again = await run_branch_worker(prototype, {"model_spec": "codex_cpa/model"}, config, DAY,
                                    providers=CODEX, runner=execute)
    assert again.status == "failed" and "保留现场" in again.report
    assert (clone / ".env.local").read_text() == "private fixture"


@pytest.mark.parametrize("text", ["<｜DSML｜function_calls>", "<|DSML|invoke>", "<tool_call>", "<function_calls>",
                                  "<tool_use>", "</tool_use>", "巡检开始。", "正在检查…",
                                  "收到，我会先检查仓库，稍后回复。", "我先核对一下配置和日志。",
                                  "**[执行只读巡检]** 将逐项核对。", "巡检开始，稍后给出结论。"])
async def test_readonly_rejects_incomplete_cli_reports_and_never_uses_text_pool(tmp_path, text):
    config = config_at(tmp_path, tasks=[task("inspect")], prototype_codex_binary=readonly_cli(tmp_path, text),
                       pool_policies={
                           "exampleprovider-go": {"any_time_min_remaining": 50, "model_spec": "fixture/go", "priority_boost": 99},
                           "codex": {"any_time_min_remaining": 50, "model_spec": "codex_cpa/work"},
                       })
    services = Services({"exampleprovider-go": 100})
    assert not (await services.run(config))["executed"]
    services.pools["codex"] = 100
    result = await services.run(config)
    assert result["status"] == "failed" and result["executed"][0]["pool_id"] == "codex"
    assert State(config.state_db_path).idle_task_last_run("inspect")["status"] == "failed"
    assert not services.model_calls


async def test_idle_retry_stops_at_three_uses_finish_time_and_resets(tmp_path):
    config = config_at(tmp_path, tasks=[task("inspect")], prototype_codex_binary=readonly_cli(tmp_path, "正在检查"),
                       pool_policies={"codex": {"any_time_min_remaining": 50, "model_spec": "codex_cpa/work"}})
    services = Services({"codex": 100})
    state = State(config.state_db_path)
    finish = NIGHT + timedelta(hours=4)
    assert (await services.run(config, clock=lambda: finish))["status"] == "failed"
    assert state.idle_task_last_run("inspect")["next_retry_at"] == (finish + timedelta(hours=1)).isoformat()
    assert not (await services.run(config, at=finish))["executed"]
    for hours in (1, 3):
        assert (await services.run(config, at=finish + timedelta(hours=hours)))["status"] == "failed"
    assert not (await services.run(config, at=finish + timedelta(days=2)))["executed"]
    services.notifier.deliver.assert_awaited_once()
    alert = services.notifier.deliver.await_args.kwargs
    assert alert["severity"] == "alert" and "连续失败 3 次" in alert["plain_text"]
    assert "没有巡检结论" in alert["plain_text"]
    config.tasks[0].prompt = "检查更新后的文件"
    await services.run(config, at=finish + timedelta(hours=4))
    assert state.idle_task_last_run("inspect")["failed_attempts"] == 1
    with state.open() as db:
        db.execute("UPDATE idle_task_retry SET failed_attempts=0")
    config.prototype_codex_binary = readonly_cli(tmp_path)
    assert (await services.run(config, at=finish + timedelta(hours=4)))["executed"][0]["status"] == "done"
    assert services.notifier.deliver.await_args.kwargs["severity"] == "info"


@pytest.mark.parametrize("verdict", ["blocked", "ready_to_merge"])
async def test_idle_decisions_reach_ops_once_per_reason(tmp_path, verdict):
    repo = make_repo(tmp_path / "repo")
    binary = tmp_path / "codex"
    reply = {"verdict": f" {verdict} ", "headline": "修复了空返回", "tests_passed": True,
             "verification": "1 项通过", "gaps": ["需要确认旧数据是否保留"] if verdict == "blocked" else []}
    binary.write_text("#!/bin/sh\nset -eu\ncat >/dev/null\necho 'result = 1' > main.py\n"
                      f"cat <<'REPORT'\n{json.dumps(reply)}\nREPORT\n")
    binary.chmod(0o700)
    config = config_at(tmp_path, prototype_auto_branch=True, prototype_codex_binary=str(binary),
                       tasks=[task("proto", kind="prototype", repo_path=str(repo), cooldown_hours=1)],
                       pool_policies={"codex": {"any_time_min_remaining": 50, "model_spec": "codex_cpa/work"}})
    services = Services({"codex": 100})
    alerts = []

    def archive(request):
        assert request.url.path == "/v1/console/ops-events"
        body = OpsEventRequest.model_validate_json(request.content)
        if body.severity == "alert":
            alerts.append(owner_text(body.text, body.source_label, body.notice))
        receipt = OpsEventResponse(evt_id="evt_fixture", bat_id="bat_fixture", alerted=body.severity == "alert")
        return httpx.Response(200, json=receipt.model_dump())

    (tmp_path / "channels.yaml").write_text("channels: [{id: tg, enabled: false}]")
    services.notifier = OpsNotifier(config_dir=tmp_path, ledger_path=tmp_path / "ledger.db",
                                    transport=httpx.MockTransport(archive),
                                    env={"HYPO_CONSOLE_TOKEN": "fixture", "HYPO_AGENT_CORE_URL": "https://core.test",
                                         "HYPO_TELEGRAM_TOPICS_FILE": str(tmp_path / "unused")})
    for at in (NIGHT, DAY):
        result = await services.run(config, at=at)
        assert result["executed"][0]["branch"] == "idle/proto"
        assert result["status"] == ("failed" if verdict == "blocked" else "ok")
    message, = alerts
    assert ("旧数据是否保留" if verdict == "blocked" else "是否合并") in message
    assert "main.py" not in message


async def test_idle_failed_child_without_reason_fails_round(tmp_path, monkeypatch):
    config = config_at(tmp_path, tasks=[task("proto", kind="prototype", repo_path=str(tmp_path))],
                       prototype_auto_branch=True,
                       pool_policies={"codex": {"any_time_min_remaining": 50, "model_spec": "codex_cpa/work"}})
    monkeypatch.setattr("hypo_agent.proactive.idle_scheduler.run_branch_worker",
                        AsyncMock(return_value=BranchResult("failed", "未完成")))
    result = await Services({"codex": 100}).run(config)
    assert result["status"] == "failed" and result["failures"] == ["idle_task_failed"]


async def test_legacy_retry_limit_binds_existing_failures_until_prompt_changes(tmp_path):
    config = config_at(tmp_path, tasks=[task("inspect")], prototype_codex_binary=readonly_cli(tmp_path),
                       pool_policies={"codex": {"any_time_min_remaining": 50, "model_spec": "codex_cpa/work"}})
    with sqlite3.connect(config.state_db_path) as db:
        db.execute("CREATE TABLE idle_task_retry(task_id TEXT PRIMARY KEY, failed_attempts INTEGER, next_retry_at TEXT)")
        db.execute("INSERT INTO idle_task_retry VALUES('inspect',25,?)", (NIGHT.isoformat(),))
        db.execute("CREATE TABLE idle_task_runs(task_id TEXT PRIMARY KEY,last_run_at TEXT,status TEXT,provider TEXT,summary TEXT)")
        db.execute("INSERT INTO idle_task_runs VALUES('inspect',?,'failed','codex','未完成检查')", (NIGHT.isoformat(),))
    services = Services({"codex": 100}, now=DAY)
    assert not (await services.run(config, dry_run=True))["executed"]
    services.notifier.deliver.assert_not_awaited()
    for _ in range(2):
        assert not (await services.run(config))["executed"]
    services.notifier.deliver.assert_awaited_once()
    assert "连续失败 25 次" in services.notifier.deliver.await_args.kwargs["plain_text"]
    config.tasks[0].prompt = "改查项目目录"
    assert (await services.run(config))["executed"][0]["status"] == "done"
    assert not State(config.state_db_path).read("SELECT * FROM idle_task_retry")


@pytest.mark.parametrize("text", ["审计确认 `<tool_use>` 和 `</tool_use>` 是文档中的示例。",
                                  "收到，检查了 12 条记录。", "我先看了 src/app.py，入口缺少校验。",
                                  "巡检开始后已完成，未发现异常。", "处理器会拒绝 `<｜DSML｜`。"])
def test_readonly_accepts_findings_and_quoted_tags(text):
    _validate_readonly_report(text)


@pytest.mark.parametrize("change", ["add", "modify", "delete", "transient"])
async def test_import_checks_paths_in_each_commit_except_deletions(tmp_path, change):
    repo = make_repo(tmp_path / "repo")
    if change in {"modify", "delete"}:
        (repo / ".env").write_text("baseline")
        git(repo, "add", ".env")
        git(repo, "commit", "-m", "Baseline")

    async def execute(argv, cwd, prompt, timeout):
        if change != "delete":
            (cwd / ".env").write_text("fixture")
            git(cwd, "add", ".env")
            git(cwd, "commit", "-m", "Update")
        if change in {"delete", "transient"}:
            git(cwd, "rm", ".env")
            git(cwd, "commit", "-m", "Remove")
        return json.dumps({"verdict": "in_progress"})

    result = await run_branch_worker(task("proto", kind="prototype", repo_path=str(repo)),
                                     {"model_spec": "codex_cpa/model"}, config_at(tmp_path), NIGHT,
                                     providers=CODEX, runner=execute)
    if change == "delete":
        assert result.status == "done" and result.branch == "idle/proto"
        assert not git(repo, "ls-tree", "idle/proto", ".env")
    else:
        assert result.status == "failed" and ".env" in result.failures[0]
        assert not git(repo, "branch", "--list", "idle/*")
        assert Path(result.worktree).is_dir()


@pytest.mark.parametrize("conflict", ["UU", "AA"])
async def test_conflicts_never_auto_commit_or_import(tmp_path, conflict):
    repo = make_repo(tmp_path / "repo")
    name = "main.py" if conflict == "UU" else "both.py"

    async def execute(argv, cwd, prompt, timeout):
        for branch in ("other", "idle/proto"):
            if branch == "other":
                git(cwd, "switch", "-c", branch)
            else:
                git(cwd, "switch", branch)
            (cwd / name).write_text(branch + "\n")
            git(cwd, "add", name)
            git(cwd, "commit", "-m", branch)
        with pytest.raises(subprocess.CalledProcessError):
            git(cwd, "merge", "other")
        return json.dumps({"verdict": "in_progress"})

    result = await run_branch_worker(task("proto", kind="prototype", repo_path=str(repo)),
                                     {"model_spec": "codex_cpa/model"}, config_at(tmp_path), NIGHT,
                                     providers=CODEX, runner=execute)
    assert result.status == "failed" and "合并冲突" in result.failures[0]
    assert git(result.worktree, "status", "--porcelain") == f"{conflict} {name}"
    assert "<<<<<<<" in Path(result.worktree, name).read_text()
    assert not git(repo, "branch", "--list", "idle/*")


@pytest.mark.parametrize("empty", [True, False])
async def test_clone_failure_only_cleans_empty_new_directory(tmp_path, monkeypatch, empty):
    repo = make_repo(tmp_path / "repo")
    config = config_at(tmp_path)
    clone = Path(config.prototype_worktree_root) / "proto"
    original = branch_worker.git

    def fail_clone(path, *args, **kwargs):
        if args[0] == "clone":
            if not empty:
                (clone / "progress").write_text("keep")
            raise branch_worker.GitError("clone failed")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(branch_worker, "git", fail_clone)
    result = await run_branch_worker(task("proto", kind="prototype", repo_path=str(repo)),
                                     {"model_spec": "codex_cpa/model"}, config, NIGHT, providers=CODEX)
    assert result.status == "failed" and "clone failed" in result.report
    if empty:
        assert not clone.exists()
    else:
        assert (clone / "progress").read_text() == "keep"


async def test_invalid_branch_reply_includes_redacted_raw_text(tmp_path):
    repo = make_repo(tmp_path / "repo")
    marker = "fixture-" + "synthetic-value"
    result = await run_branch_worker(task("proto", kind="prototype", repo_path=str(repo)),
                                     {"model_spec": "codex_cpa/model"}, config_at(tmp_path), NIGHT,
                                     providers=CODEX, runner=AsyncMock(return_value="模型只返回文本\ntoken=" + marker))
    assert result.status == "failed" and "模型只返回文本" in result.report and marker not in result.report


@pytest.mark.parametrize("verdict", ["ready_to_merge", "blocked"])
async def test_quiet_decisions_and_blocked_episode(tmp_path, verdict):
    repo = make_repo(tmp_path / "repo")
    binary = tmp_path / "codex"
    binary.write_text("""#!/bin/sh
set -eu
cat >/dev/null
echo 'result = 1' > main.py
cat "$(dirname "$0")/reply"
""")
    binary.chmod(0o700)
    config = config_at(tmp_path, prototype_auto_branch=True, prototype_codex_binary=str(binary),
                       propose_quiet_start_hour=23, propose_quiet_end_hour=9,
                       tasks=[task("proto", kind="prototype", repo_path=str(repo))],
                       pool_policies={"codex": {"any_time_min_remaining": 50, "model_spec": "codex_cpa/work"}})
    services = Services({"codex": 100})
    reply = {"verdict": verdict, "tests_passed": True, "verification": "检查通过", "gaps": ["需要确定旧格式"]}
    (tmp_path / "reply").write_text(json.dumps(reply))
    await services.run(config)
    services.notifier.deliver.assert_awaited_once()
    assert services.notifier.deliver.await_args.kwargs["severity"] == "info"

    def alerts():
        return [call.kwargs for call in services.notifier.deliver.await_args_list if call.kwargs["severity"] == "alert"]

    reply["gaps"] = ["请确认旧版格式"]
    (tmp_path / "reply").write_text(json.dumps(reply))
    await services.run(config, at=DAY)
    if verdict == "ready_to_merge":
        assert not alerts()
        return
    first, = alerts()
    assert "需要确定旧格式" in first["plain_text"]
    await services.run(config, at=DAY + timedelta(hours=2))
    assert len(alerts()) == 2 and "停止自动重试" in alerts()[1]["plain_text"]
    state = State(config.state_db_path)
    with state.open() as db:
        db.execute("UPDATE idle_task_retry SET failed_attempts=0")
    await services.run(config, at=DAY + timedelta(hours=3))
    assert len(alerts()) == 3 and alerts()[2]["dedup_key"] != first["dedup_key"]


async def test_stopped_alert_retries_until_confirmed_and_resets_after_success(tmp_path):
    config = config_at(tmp_path, tasks=[task("inspect", cooldown_hours=1)],
                       propose_quiet_start_hour=23, propose_quiet_end_hour=9,
                       prototype_codex_binary=readonly_cli(tmp_path, "巡检开始"),
                       pool_policies={"codex": {"any_time_min_remaining": 50, "model_spec": "codex_cpa/work"}})
    services = Services({"codex": 100})
    state = State(config.state_db_path)
    for hours in (0, 1, 3):
        await services.run(config, at=NIGHT + timedelta(hours=hours))
    services.notifier.deliver.assert_not_awaited()
    assert not state.idle_task_last_run("inspect")["alerted"]
    services.notifier.deliver.return_value = DeliveryResult(True, True, alerted=False)
    failed = await services.run(config, at=DAY)
    assert not failed["executed"] and "idle_alert_unconfirmed" in failed["failures"]
    assert not state.idle_task_last_run("inspect")["alerted"]
    services.notifier.deliver.return_value = DeliveryResult(True, True, alerted=True)
    for _ in range(2):
        assert not (await services.run(config, at=DAY))["executed"]
    first, retry = services.notifier.deliver.await_args_list
    assert first == retry and state.idle_task_last_run("inspect")["alerted"] == "stopped"
    with state.open() as db:
        db.execute("UPDATE idle_task_retry SET failed_attempts=0")
    config.prototype_codex_binary = readonly_cli(tmp_path)
    assert (await services.run(config, at=DAY))["executed"][0]["status"] == "done"
    config.prototype_codex_binary = readonly_cli(tmp_path, "巡检开始")
    for hours in (1, 2, 4):
        await services.run(config, at=DAY + timedelta(hours=hours))
    again = services.notifier.deliver.await_args.kwargs
    assert again["severity"] == "alert" and again["dedup_key"] != first.kwargs["dedup_key"]
