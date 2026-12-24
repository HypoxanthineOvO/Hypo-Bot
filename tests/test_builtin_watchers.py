"""Smoke & unit tests for built-in watchers, mail_cli, and Hypo-Bot service watchdog."""
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys

from hypo_agent.ops_notify import agenda_watch, coding_watch, mail_cli, mail_store
from scripts import service_watchdog


def test_builtin_watcher_imports_and_defaults():
    assert hasattr(coding_watch, "main")
    assert hasattr(agenda_watch, "main")
    assert hasattr(mail_cli, "main")
    assert hasattr(mail_store, "MailStore")


def test_watchdog_defaults_to_core_and_accepts_configured_units(tmp_path, monkeypatch):
    calls = []

    def runner(argv, **_):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="Id=hypo-bot-core.service\nLoadState=loaded\n")

    monkeypatch.delenv("HYPO_WATCHDOG_UNITS", raising=False)
    monkeypatch.delenv("HYPO_WATCHDOG_CORE_UNIT", raising=False)
    service_watchdog.run_watchdog(state_dir=tmp_path, runner=runner, dry_run=True)
    assert calls[-1][4:] == ["hypo-bot-core.service"]
    monkeypatch.setenv("HYPO_WATCHDOG_UNITS", "custom-core.service custom-adapter.service")
    service_watchdog.run_watchdog(state_dir=tmp_path, runner=runner, dry_run=True)
    assert calls[-1][4:] == ["custom-core.service", "custom-adapter.service"]


def test_watchdog_systemctl_scope_user_and_system(tmp_path, monkeypatch):
    monkeypatch.delenv("HYPO_WATCHDOG_SYSTEMCTL_SCOPE", raising=False)
    assert service_watchdog.build_systemctl_cmd(["show", "core.service"]) == ["systemctl", "--user", "show", "core.service"]
    assert service_watchdog.build_systemctl_cmd(["restart", "core.service"], scope="system") == [
        "systemctl", "restart", "core.service"
    ]

    monkeypatch.setenv("HYPO_WATCHDOG_SYSTEMCTL_SCOPE", "system")
    assert service_watchdog.build_systemctl_cmd(["start", "core.service"]) == ["systemctl", "start", "core.service"]
    assert service_watchdog.build_systemctl_cmd(["start", "core.service"], scope="user") == [
        "systemctl", "--user", "start", "core.service"
    ]

    commands = []
    unit_state = {"active": "failed", "result": "exit-code"}

    def fake_subprocess_run(cmd, **_):
        commands.append(cmd)
        if "show" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0,
                stdout=(
                    f"Id=core.service\nLoadState=loaded\n"
                    f"ActiveState={unit_state['active']}\nResult={unit_state['result']}\n"
                ),
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="")

    monkeypatch.setenv("HYPO_WATCHDOG_CORE_UNIT", "core.service")
    monkeypatch.delenv("HYPO_WATCHDOG_UNITS", raising=False)
    monkeypatch.setattr(service_watchdog.subprocess, "run", fake_subprocess_run)

    # Env var selects system scope (no --user for show, reset-failed, start).
    rc, res = service_watchdog.run_watchdog(state_dir=tmp_path / "sys")
    assert rc == 0 and res.recovered == ["core.service"]
    assert commands == [
        ["systemctl", "show", "--no-pager", "-p", "Id,LoadState,ActiveState,SubState,Result,InvocationID", "core.service"],
        ["systemctl", "reset-failed", "core.service"],
        ["systemctl", "start", "core.service"],
    ]

    # CLI --scope system restarts active stuck core without --user.
    commands.clear()
    unit_state.update(active="active", result="success")
    monkeypatch.setattr(service_watchdog, "_http_probe", lambda *_, **__: 503)
    state_dir = tmp_path / "restart"
    for _ in range(3):
        service_watchdog.main(["--scope", "system", "--state-dir", str(state_dir)])
    assert commands[-1] == ["systemctl", "restart", "core.service"]

    # Non-zero start/reset-failed must warn and return rc=1 instead of silent success.
    def failing_subprocess_run(cmd, **_):
        if "show" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0,
                stdout="Id=core.service\nLoadState=loaded\nActiveState=failed\nResult=exit-code\n",
            )
        if "reset-failed" in cmd:
            return subprocess.CompletedProcess(cmd, 1, stderr="Access denied")
        return subprocess.CompletedProcess(cmd, 1, stderr="Interactive authentication required.")

    monkeypatch.setattr(service_watchdog.subprocess, "run", failing_subprocess_run)
    rc, failed_res = service_watchdog.run_watchdog(state_dir=tmp_path / "denied", scope="system")
    assert rc == 1 and failed_res.failed == ["core.service"]
    assert any("[WARN] reset-failed core.service rc=1" in line for line in failed_res.log_lines)
    assert any("[ERROR] failed to start core.service rc=1" in line for line in failed_res.log_lines)
    monkeypatch.setattr(service_watchdog.subprocess, "run", fake_subprocess_run)

    commands.clear()
    service_watchdog.main(["--scope", "user", "--state-dir", str(tmp_path / "usr"), "--dry-run"])
    assert commands[0][:3] == ["systemctl", "--user", "show"]

    commands.clear()
    monkeypatch.setenv("HYPO_WATCHDOG_SYSTEMCTL_SCOPE", "user")
    service_watchdog.main(["--system", "--state-dir", str(tmp_path / "flag"), "--dry-run"])
    assert commands[0][:2] == ["systemctl", "show"]

    monkeypatch.setenv("HYPO_WATCHDOG_SYSTEMCTL_SCOPE", "bogus")
    rc, bad = service_watchdog.run_watchdog(state_dir=tmp_path / "bad")
    assert rc == 1 and "invalid systemctl scope" in bad.log_lines[0]


def test_mail_store_roundtrip(tmp_path: Path):
    db = tmp_path / "mail.db"
    store = mail_store.MailStore(db)
    assert store.search(query="test") == []
    assert db.exists()


def test_mail_cli_reads_local_archive_without_plugin(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HYPO_MAIL_CLI", str(tmp_path / "absent"))
    db = tmp_path / "mail archive.db"
    today = datetime.now(timezone.utc).isoformat()
    mail_id = mail_store.MailStore(db).upsert(
        fingerprint="fixture", account_id="work", account_label="Work", subject="Meeting",
        sender="organizer@example.test", date_iso=today, received_iso=today, snippet="agenda", body_text="agenda",
    )
    assert mail_cli.main(["--archive-db", str(db), "search", "Meeting", "--live"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["sync"] == {"archived": 0, "accounts": 0, "failed_accounts": 0, "available": False}
    assert [item["mail_id"] for item in result["items"]] == [mail_id]
    assert mail_cli.main(["--archive-db", str(db), "accounts"]) == 0
    assert json.loads(capsys.readouterr().out) == {"accounts": [], "available": False}


def test_mail_cli_delegates_sync_and_reads_plugin_archive(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
    cli = tmp_path / "stub hypo-mail"
    cli.write_text(f"#!{sys.executable}\n" + """\
from datetime import datetime, timezone
from pathlib import Path
import json
import sys
from hypo_agent.ops_notify.mail_store import MailStore

_, db, _, policy, command, *args = sys.argv[1:]
assert Path(policy).name == 'mail policy.yaml'
assert command == 'sync' and args == ['--days', '30', '--account=work']
today = datetime.now(timezone.utc).isoformat()
MailStore(db).upsert(fingerprint='fixture', account_id='work', account_label='Work',
    subject='Meeting', sender='organizer@example.test', date_iso=today, received_iso=today,
    snippet='agenda', body_text='agenda')
print(json.dumps({'archived': 1, 'accounts': 1, 'failed_accounts': 0}))
""", encoding="utf-8")
    cli.chmod(0o700)
    monkeypatch.setenv("HYPO_MAIL_CLI", str(cli))
    assert mail_cli.main(["--archive-db", str(tmp_path / "mail archive.db"),
                          "--policy", str(tmp_path / "mail policy.yaml"),
                          "search", "Meeting", "--account", "work", "--live"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["sync"] == {"archived": 1, "accounts": 1, "failed_accounts": 0}
    assert [item["subject"] for item in result["items"]] == ["Meeting"]


def test_active_core_reports_three_business_failures_without_restart(ctx, tmp_path, monkeypatch):
    from hypo_agent.proactive.llm import LlmError, failure_detail

    duty = ctx.duty
    slot = "builtin:x_radar"
    error = LlmError("auth_failed", provider="test", model="radar", status=401, stage="x_radar.select")
    for _ in range(3):
        health = duty.start_slot(slot, "x_radar")
        duty.finish_slot(slot, health, "system", {}, failure_detail(error, slot))
    assert health["started_at"] and health["finished_at"] and health["last_output_at"] is None
    calls = []

    def runner(args, **kwargs):
        calls.append(args[0])
        return subprocess.CompletedProcess(args, 0, stdout="Id=core.service\nLoadState=loaded\nActiveState=active\n")

    monkeypatch.delenv("HYPO_WATCHDOG_UNITS", raising=False)
    monkeypatch.setenv("HYPO_WATCHDOG_CORE_UNIT", "core.service")
    monkeypatch.setenv("HYPO_AGENT_DATA_DIR", str(tmp_path / "missing"))
    monkeypatch.delenv("HYPO_AGENT_DB_PATH", raising=False)

    def check(core_db=ctx.store.db_path):
        return service_watchdog.run_watchdog(state_dir=tmp_path, core_db=core_db,
                                             runner=runner, http_probe=lambda *args, **kwargs: 200)

    rc, skipped = check(None)
    assert rc == 0 and any("HYPO_AGENT_DB_PATH" in line for line in skipped.log_lines)
    monkeypatch.setenv("HYPO_AGENT_DATA_DIR", str(ctx.store.db_path.parent))
    assert check(None)[1].unhealthy_slots == [slot]
    monkeypatch.setenv("HYPO_AGENT_DB_PATH", str(tmp_path / "missing.db"))
    assert calls == ["show", "show"]
    calls.clear()
    rc, result = check()
    assert rc == 1 and result.unhealthy_slots == [slot]
    assert "auth_failed" in result.log_lines[0]
    duty.finish_slot(slot, duty.start_slot(slot, "x_radar"), "system", {"materials": ["fixture"]})
    assert ctx.gate.meta_get("duty:slot:" + slot)["last_output_at"]
    assert check()[0] == 0 and calls == ["show", "show"]


def test_scheduled_morning_agenda_keeps_only_timed_reminder(monkeypatch):
    from unittest.mock import Mock
    send = Mock(return_value=True)
    monkeypatch.setattr(agenda_watch, "send", send)
    plan = {"tasks": [{"id": "test", "date": "2026-12-08", "time": "09:30", "title": "开会"}]}
    now = datetime(2026, 12, 8, 9, 0, tzinfo=agenda_watch.TZ)
    assert agenda_watch.run_tick(now=now, fetch=lambda: plan)
    send.assert_called_once()
    assert send.call_args.args[1]["dedup_key"].startswith("agenda:reminder:")


def test_coding_watch_distinguishes_subagents_and_pipelines_from_main_threads():
    filtered = [
        # AGY external subagent resume turn (Turn 2 loses prefix in question, kept in first_prompt)
        {"provider": "vspi", "cwd": "/work/repo", "first_prompt": "你是受父协调 Agent（AGY 主线）委派的外置单跳子代理。", "question": "## 续接跟进指令 请继续写完"},
        # AGY external subagent running in sandbox worktree
        {"provider": "codex", "cwd": "/scratch/users/demo-user/AGY-Subagents/Workspace/Hypo/worktrees/run1", "question": "继续修 bug"},
        # VSPi pipeline non-default profile
        {"provider": "vspi", "cwd": "/home/demo-user/Workspace/Hypo/Hypo-Writer", "profile_name": "robotics-news-editor", "question": "整理新闻"},
        # VSPi picture pipeline step falling back to agent profile
        {"provider": "vspi", "cwd": "/home/demo-user/Workspace/Hypo/Hypo-Writer", "profile_name": "agent", "question": "# 本期配图\n先读 /home/demo-user/Workspace/Hypo/Hypo-Writer/workspace/series/news-pipeline/issues/ai-news/2026-12-11/pack.json"},
        # Independent read-only auditor spawned via vspi exec
        {"provider": "vspi", "cwd": "/home/demo-user/Workspace/Hypo/Hypo-Failover", "question": "你是「Hypo-Failover」的严格**只读**架构与安全审计员。"},
        # Smoke / latency probes
        {"provider": "vspi", "cwd": "/home/demo-user", "question": "Reply with exact string OK_DEMO_OPUS and nothing else."},
        {"provider": "vspi", "cwd": "/home/demo-user/Workspace/Hypo/Hypo-Writer", "question": "只回复 NOON_DIRECT_OK，不要改任何文件。"},
        # OpenCode pipeline temporary sandbox
        {"provider": "opencode", "cwd": "/home/demo-user/Workspace/Hypo/Hypo-Writer/.pipeline/tmp/info/writer-context", "title": "新闻撰写"},
        # Codex native subagent & exec
        {"provider": "codex", "cwd": "/work/repo", "source": {"subagent": {"thread_spawn": {"depth": 1}}}, "question": "review"},
        {"provider": "codex", "cwd": "/work/repo", "source": "exec", "originator": "codex_exec", "question": "audit"},
    ]
    for record in filtered:
        assert coding_watch.is_subagent_record(record), f"should filter: {record}"

    kept = [
        # Genuine user main threads, including discussions ABOUT subagents or noon pipeline
        {"provider": "antigravity", "cwd": "/home/demo-user/Workspace/Experiments/Demo-GPU-Sim", "session_title": "3090Ti 低温功耗建模规划", "question": "为啥你的 subagent 不是 GPT 啊？"},
        {"provider": "codex", "cwd": "/home/demo-user/Workspace/Hypo/Hypo-Agent", "source": "vscode", "originator": "Codex Desktop", "thread_source": "user", "session_title": "排查 Demo 直连隧道不稳定", "question": "帮我看看隧道为什么掉线"},
        {"provider": "vspi", "cwd": "/home/demo-user/Workspace/Experiments/Scene-Complexity", "profile_name": "agent", "question": "了解本仓库状态，规划我们接下来的科研计划"},
        {"provider": "dsh", "cwd": "/home/demo-user/Workspace/Hypo/Hypo-Agent", "session_title": "梳理需求进度与上游合并", "question": "帮我梳理一下之前我提出过的需求"},
        {"provider": "antigravity", "cwd": "/home/demo-user/Workspace/Hypo/Hypo-Writer", "session_title": "优化午报流水线", "question": "帮我看看今天午报配图怎么总选歪"},
        # Main thread discussing subagent prompt templates must not be muted
        {"provider": "antigravity", "cwd": "/home/demo-user/Workspace/Hypo/Hypo-Workflow", "first_prompt": "帮我评审这段模板里的 ## 最终输出硬性格式协议（必须严格遵守）写得合不合理", "question": "再改一版"},
        # Session that started with a smoke check but continued into real work
        {"provider": "vspi", "cwd": "/home/demo-user/Workspace/Hypo/Hypo-Agent", "profile_name": "agent", "first_prompt": "只回复 OK", "question": "帮我排查一下 Telegram 重试延迟"},
    ]
    for record in kept:
        assert not coding_watch.is_subagent_record(record), f"should keep: {record}"
