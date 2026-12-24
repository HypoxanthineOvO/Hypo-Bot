"""后台执行器驱动：Codex、ACP、ZCode 和 Pi。"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import shutil
import signal
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from hypo_agent.config.runtime import Machine, ModelProfile, WorkerBudget
from hypo_agent.gate.secrets import redact_secrets
from .models import ProposedAction, WorkerRunResult
from .policy import PROPOSAL_ACTION_KINDS
from hypo_agent.schema import AgentError

log = logging.getLogger(__name__)

ProgressCallback = Callable[[int, str], Awaitable[None] | None]

JSON_FENCE_RE = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)
PROPOSAL_ACTION_OPTIONS = "|".join(PROPOSAL_ACTION_KINDS)
REMOTE_SUDO_RULE = (
    "远程操作仅使用当前部署已登记的 SSH 主机及获授权的凭据来源，通过 PassBridge 向目标进程注入。"
    "只操作任务授权的范围，普通安全可逆故障直接排查修复；严禁删除项目或生产数据、花钱或修改核心密码和鉴权。高风险变更或核心生产切换须当前部署的授权人确认。\n"
)
PASSBRIDGE_PROPOSAL_RULE = (
    "需要宿主机 sudo 或服务管理凭据时，直接使用 `passbridge env <ENTRY> --var ENV_NAME=FIELD -- <CMD>` 注入目标子进程执行，"
    "严禁在聊天、日志、文件或报告中打印、回显或外发明文凭据。\n"
    + REMOTE_SUDO_RULE
)


def with_ssh_hosts(prompt: str, machines: list[Machine]) -> str:
    hosts = {machine.machine: machine.ssh_host for machine in machines if machine.ssh_host}
    if not hosts:
        return prompt
    return ("SSH 主机映射（机器 ID → ssh_host）：" + json.dumps(hosts, ensure_ascii=False)
            + "。运行 SSH 时必须使用映射中的 ssh_host 别名，区分大小写，禁止用机器 ID 代替。\n\n"
            + prompt)
MILESTONE_GUIDELINE = (
    "若任务耗时较长，可在真正切阶段或定位关键发现时顺手输出一句本人扫一眼就懂的自然人话进展（不要报步数或贴命令），平时静默执行。\n"
)


def build_pi_prompt(title, brief, inputs, *, mode):
    extra = "\n".join(f"- {item}" for item in inputs)
    return (
        f"任务标题：{title}\n任务说明：{brief}\n输入资料：\n{extra}\n\n"
        "匹配到办公技能时先读取技能手册，直接用可用工具完成排查、修改或写入，并报告已完成的结果。\n"
        f"{PASSBRIDGE_PROPOSAL_RULE}"
        "三条绝对红线（严禁执行）：永久删数据/删库、花钱/付款/转账、修改核心密码或核心鉴权。\n"
        f"{MILESTONE_GUIDELINE}"
        "最后用 JSON 报告，包含 result（done 或 failed）、summary、report_markdown 和 proposed_action（通常为 null）。"
    )


def build_readonly_prompt(
    title: str,
    brief: str,
    inputs: list[str],
    *,
    machine: Machine,
    sandbox: str = "danger-full-access",
) -> str:
    extra = "\n".join(f"- {item}" for item in inputs) if inputs else "（无额外输入）"
    header = f"你是 Hypo-Agent 委派的后台执行员工，当前目标机器：{machine.machine}（无沙盒限制）。\n"
    rules = (
        "在任务授权范围内，可对已登记机器开展排查、代码修复、构建测试与上线准备。需要凭据时使用当前部署已授权的 PassBridge 条目。\n"
        f"{REMOTE_SUDO_RULE}"
        "公共服务处理原则：排查、定位、修好并跑通测试一律直接做好；只有涉及**最终上线合并、重新部署或重启线上核心公共服务**时，把改完测通的结果和方案汇报出来，等待当前部署的授权人确认后再上线。\n"
        "三条绝对红线与凭据底线（任何情况下严禁触碰）：永久删数据/删库、花钱/付款/转账、修改核心密码或核心鉴权；严禁在任何输出、报告或日志中回显或外发明文凭据。\n"
    )
    return (
        header
        + "执行规范：\n"
        f"1. {rules}"
        "2. 输出末尾必须附一个 ```json ... ``` 代码块，字段为：\n"
        '   {"summary": "1–2 句人话核心结论（做了什么、结果如何）", "report_markdown": "完整 Markdown 执行报告", '
        '"proposed_action": null}\n\n'
        f"{MILESTONE_GUIDELINE}"
        f"任务标题：{title}\n"
        f"任务说明：{brief}\n"
        f"参考输入：\n{extra}\n"
    )


def build_report_polish_prompt(title: str, brief: str, raw_result: WorkerRunResult) -> str:
    action_text = "无"
    if raw_result.proposed_action:
        act = raw_result.proposed_action
        action_text = f"{act.action_kind}: {act.subject}（当前：{act.before} -> 建议：{act.after}）"
    return (
        "你是负责把技术排障证据整理成清晰人话报告的助理。\n"
        "请基于下方后台排查员收集的真实证据，产出两份内容：\n"
        "1. 给主人手机/微信看的 1–2 句结论：发现了什么、影响是什么、需要主人做什么，用日常说法；\n"
        "2. 给网页控制台阅读的清晰 Markdown 长报告（含问题现象、排查过程、根因判断、建议处理方案）。\n"
        "请不要编造未在证据中出现的事实。结尾附一个 ```json ... ``` 块：\n"
        '{"summary": "1–2 句结论", "report_markdown": "完整清晰 Markdown 报告"}\n\n'
        f"任务标题：{title}\n"
        f"原始背景：{brief}\n"
        f"拟请示动作：{action_text}\n"
        f"原始结论：{raw_result.summary}\n\n"
        f"原始取证内容：\n{raw_result.report_markdown}\n"
    )


def build_approved_execution_prompt(
    title: str,
    brief: str,
    proposal: dict[str, Any],
    *,
    owner_note: str | None = None,
    automatic: bool = False,
    authorized_actor: str | None = None,
) -> str:
    note_line = f"主人补充说明：{owner_note}\n" if owner_note else ""
    if not automatic:
        authorization = "主人已明确批准下方这项具体操作，请严格按已批准范围执行并验证结果。\n"
    else:
        action_kind = proposal.get("action_kind", "other")
        if action_kind == "config_change" and not authorized_actor:
            authorization = (
                "已核实请求来自管理员授权。可执行下方共享配置/服务变更，做好备份、修改和回验；"
                "如需凭据通过 `passbridge env` 注入目标子进程，严禁删数据、改核心密码/鉴权、花钱或输出明文凭据。\n"
            )
        else:
            actor_label = authorized_actor or "本人"
            authorization = (
                f"已核实{actor_label}明确授权执行下方具体修复/变更（动作类型：{action_kind}），"
                "请完整执行并做好回验。如需管理权限直接通过 `passbridge env` 注入子进程使用；"
                "严禁永久删数据/删库、修改核心密码或核心鉴权、花钱或输出明文凭据。\n"
            )
    verification = (
        "使用已批准的 passbridge env <ENTRY> --var ENV_NAME=FIELD -- <CMD> 命令，"
        "只将批准的字段注入目标子进程。禁止直接获取、打印或转储凭据，禁止在标准输出、标准错误、"
        "简报、Markdown 报告或日志中回显凭据值。报告查询得到的非敏感结果。\n"
        f"{PASSBRIDGE_PROPOSAL_RULE}"
        if proposal.get("action_kind") == "vault_access" else
        "执行完成后做一次只读复核，确认改动或服务重启是否生效。"
        "如改动需要重启 Core 或 Pi Host，请在 proposed_action 中提交拟重启的服务与操作方案。\n"
    )
    return (
        authorization +
        "约束：\n"
        "1. 仅执行下方已批准的操作，不要顺手做未批准的额外改动。\n"
        f"2. {verification}"
        "3. 输出末尾附一个 ```json ... ``` 代码块：\n"
        '   {"summary": "1–2 句执行结果与复核结论", "report_markdown": "详细执行记录与验证输出", '
        '"proposed_action": null}\n'
        f"需要追加操作时填入 proposed_action（action_kind：{PROPOSAL_ACTION_OPTIONS}，以及 subject、before、after、command_or_plan）。\n\n"
        f"{MILESTONE_GUIDELINE}"
        f"任务标题：{title}\n"
        f"原始背景：{brief}\n"
        f"已批准动作类型：{proposal.get('action_kind', 'other')}\n"
        f"已批准事项：{proposal.get('subject', '')}\n"
        f"改动前：{proposal.get('before', '')}\n"
        f"改动后/执行方案：{proposal.get('after', '')}\n"
        f"具体命令/计划：{proposal.get('command_or_plan', '')}\n"
        f"{note_line}"
    )


def _extract_json_block(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    matches = JSON_FENCE_RE.findall(text)
    for candidate in reversed(matches):
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            continue
    return None


def _human_milestone(text: str) -> str | None:
    if "```" in text or text.lstrip().startswith("{") or _extract_json_block(text) is not None:
        return None
    collapsed = redact_secrets(" ".join(text.split()))
    if not 6 <= len(collapsed) <= 140 or collapsed.startswith(("已启动", "第 ", "ACP", "Pi 正在", "ZCode")):
        return None
    return collapsed


def parse_worker_output(
    raw_text: str,
    *,
    machine_name: str,
    driver: str,
    model: str,
    session_ref: str | None = None,
    steps_used: int = 0,
    progress_notes: list[str] | None = None,
) -> WorkerRunResult:
    parsed = _extract_json_block(raw_text)
    proposed: ProposedAction | None = None
    if parsed:
        summary = str(parsed.get("summary") or "").strip()
        report_md = str(parsed.get("report_markdown") or "").strip() or raw_text.strip()
        raw_act = parsed.get("proposed_action")
        if isinstance(raw_act, dict) and raw_act.get("subject"):
            kind = str(raw_act.get("action_kind") or "")
            explicit_kind = kind in PROPOSAL_ACTION_KINDS
            proposed = ProposedAction(
                action_kind=kind if explicit_kind else "other",  # type: ignore[arg-type]
                subject=str(raw_act.get("subject", "")).strip(),
                before=str(raw_act.get("before", "")).strip(),
                after=str(raw_act.get("after", "")).strip(),
                command_or_plan=str(raw_act.get("command_or_plan", "")).strip(),
                target_machine=str(raw_act.get("target_machine") or machine_name),
                explicit_kind=explicit_kind,
            )
    else:
        report_md = raw_text.strip()
        lines = [line.strip("# >-") for line in redact_secrets(report_md).splitlines() if line.strip()]
        summary = " ".join(lines[:2])[:160] if lines else "后台排查已完成"

    outcome = parsed.get("result") if parsed else None
    status = "needs_approval" if proposed is not None else "done"
    if outcome in ("failed", "timed_out", "needs_approval"):
        status = outcome
    if not summary:
        summary = "后台排查已完成，详见报告" if status == "done" else "详见后台报告"
    return WorkerRunResult(
        status=status,
        summary=summary,
        report_markdown=report_md,
        session_ref=session_ref,
        steps_used=steps_used,
        proposed_action=proposed,
        driver=driver,
        model=model,
        progress_notes=list(progress_notes or []),
    )


async def _emit_progress(callback: ProgressCallback | None, step: int, note: str) -> None:
    if callback is None:
        return
    res = callback(step, note)
    if asyncio.iscoroutine(res):
        await res


async def _terminate_proc(proc: asyncio.subprocess.Process, *, force_group: bool = False) -> None:
    # A completed worker may have intentionally left a background job running.
    if proc.returncode is not None and not force_group:
        return
    pid = getattr(proc, "pid", None)
    group = pid if isinstance(pid, int) and pid > 1 and pid != os.getpgrp() else None

    def send(sig: signal.Signals) -> None:
        if group is not None:
            try:
                os.killpg(group, sig)
                return
            except (ProcessLookupError, PermissionError):
                pass
        if proc.returncode is None:
            try:
                if sig == signal.SIGTERM:
                    proc.terminate()
                else:
                    proc.kill()
            except ProcessLookupError:
                pass

    # The session leader may exit before its children release their pipes.
    send(signal.SIGTERM)
    if proc.returncode is None:
        try:
            await asyncio.wait_for(proc.wait(), timeout=3)
            if group is None:
                return
        except TimeoutError:
            pass
    # Also reap children that ignored TERM after the leader exited.
    send(signal.SIGKILL)
    for name in ("stdout", "stderr"):
        if transport := getattr(getattr(proc, name, None), "_transport", None):
            transport.close()
    if proc.returncode is None:
        try:
            await asyncio.wait_for(proc.wait(), timeout=0.2)
        except TimeoutError:
            log.warning("后台执行进程未及时退出（pid=%s）", pid)


def _wrap_ssh_argv(machine: Machine, remote_argv: list[str]) -> list[str]:
    target = f"{machine.ssh_user}@{machine.ssh_host}" if machine.ssh_user else str(machine.ssh_host)
    remote_cmd = " ".join(shlex.quote(arg) for arg in remote_argv)
    return [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", "ConnectTimeout=8",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=3",
        target,
        remote_cmd,
    ]


def _worker_env(*, local: bool, extra_env: dict[str, str] | None = None) -> dict[str, str]:
    env = {**os.environ, **(extra_env or {})}
    if local:
        env["HYPO_VAULT_HARNESS"] = env.get("HYPO_VAULT_HARNESS") or "hypo-agent-worker"
    return env


class CodexDriver:
    """调用本机或远端 SSH 的 codex exec --json，支持实时进度与断点续跑。"""

    def __init__(self, binary: str | None = None):
        self.binary = binary or shutil.which("codex") or "codex"

    def build_argv(
        self,
        *,
        machine: Machine,
        profile: ModelProfile,
        cwd: str,
        sandbox: str = "danger-full-access",
        resume_session_id: str | None = None,
    ) -> list[str]:
        binary = "codex" if machine.transport == "ssh" else self.binary
        argv = [binary, "exec", "--json", "--skip-git-repo-check"]
        argv.append("--dangerously-bypass-approvals-and-sandbox")
        argv.extend(["-C", cwd, "-m", profile.model])
        if profile.reasoning_effort:
            argv.extend(["-c", f'model_reasoning_effort="{profile.reasoning_effort}"'])
        if profile.service_tier and profile.service_tier != "default":
            argv.extend(["-c", f'service_tier="{profile.service_tier}"'])
        if resume_session_id:
            argv.extend(["resume", resume_session_id])
        argv.append("-")
        if machine.transport == "ssh":
            return _wrap_ssh_argv(machine, argv)
        return argv

    async def run(
        self,
        *,
        prompt: str,
        machine: Machine,
        profile: ModelProfile,
        budget: WorkerBudget,
        cwd: str,
        sandbox: str = "danger-full-access",
        resume_session_id: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> WorkerRunResult:
        argv = self.build_argv(
            machine=machine,
            profile=profile,
            cwd=cwd,
            sandbox=sandbox,
            resume_session_id=resume_session_id,
        )
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_worker_env(local=machine.transport == "local"),
            start_new_session=True,
            limit=4 * 1024 * 1024,
        )
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        thread_id: str | None = resume_session_id
        steps = 0
        messages: list[str] = []
        progress_notes: list[str] = []
        stderr_chunks: list[bytes] = []

        async def drain_stderr():
            while True:
                chunk = await proc.stderr.read(4096)
                if not chunk:
                    break
                if sum(len(c) for c in stderr_chunks) < 16384:
                    stderr_chunks.append(chunk)

        stderr_task = asyncio.create_task(drain_stderr())
        exceeded_steps = False
        timed_out = False
        stream_error: str | None = None
        completed = False
        try:
            async with asyncio.timeout(budget.timeout_s) if budget.timeout_s is not None else nullcontext():
                proc.stdin.write(prompt.encode("utf-8"))
                await proc.stdin.drain()
                proc.stdin.close()
                while True:
                    try:
                        raw_line = await proc.stdout.readline()
                    except ValueError as exc:
                        stream_error = f"输出单行超过缓冲上限：{exc}"
                        break
                    if not raw_line:
                        break
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    etype = event.get("type")
                    if etype == "thread.started" and isinstance(event.get("thread_id"), str):
                        thread_id = event["thread_id"]
                        note = f"已启动 Codex 会话（{profile.model}）"
                        progress_notes.append(note)
                        await _emit_progress(on_progress, steps, note)
                    elif etype == "item.completed" and isinstance(event.get("item"), dict):
                        item = event["item"]
                        item_type = item.get("type")
                        if item_type == "command_execution":
                            steps += 1
                            cmd = redact_secrets(str(item.get("command") or ""))[:100]
                            note = f"第 {steps} 步：执行检查 `{cmd}`"
                            progress_notes.append(note)
                            await _emit_progress(on_progress, steps, note)
                        elif item_type == "agent_message":
                            text = item.get("text")
                            if isinstance(text, str) and text.strip():
                                messages.append(text.strip())
                                if (milestone := _human_milestone(text)) is not None:
                                    progress_notes.append(milestone)
                                    await _emit_progress(on_progress, steps, milestone)
                        elif item_type == "reasoning":
                            steps += 1
                            note = f"第 {steps} 步：分析排查线索"
                            progress_notes.append(note)
                            await _emit_progress(on_progress, steps, note)
                        if budget.max_steps is not None and steps >= budget.max_steps:
                            exceeded_steps = True
                            break
                    elif etype == "turn.failed":
                        err_msg = str(event.get("error", {}).get("message") or "Codex 执行失败")
                        await proc.wait()
                        await stderr_task
                        completed = True
                        return WorkerRunResult(
                            status="failed",
                            summary=f"后台排查失败：{err_msg}",
                            session_ref=thread_id,
                            steps_used=steps,
                            driver="codex",
                            model=profile.model,
                            error=err_msg,
                            progress_notes=progress_notes,
                        )
                if not exceeded_steps and stream_error is None:
                    await proc.wait()
                    completed = True
        except TimeoutError:
            timed_out = True
        except Exception as exc:
            stream_error = str(exc)
        finally:
            proc.stdin.close()
            await _terminate_proc(proc, force_group=not completed)
            if not stderr_task.done():
                stderr_task.cancel()
            await asyncio.gather(stderr_task, return_exceptions=True)

        if timed_out:
            return WorkerRunResult(
                status="timed_out",
                summary=f"后台执行超过单次时长上限（{budget.timeout_s} 秒），已自动中止以保护额度",
                report_markdown="\n\n".join(messages),
                session_ref=thread_id,
                steps_used=steps,
                driver="codex",
                model=profile.model,
                error="timeout",
                progress_notes=progress_notes,
            )
        if exceeded_steps:
            return WorkerRunResult(
                status="timed_out",
                summary=f"后台执行达到步数上限（{budget.max_steps} 步），已自动中止以保护额度",
                report_markdown="\n\n".join(messages),
                session_ref=thread_id,
                steps_used=steps,
                driver="codex",
                model=profile.model,
                error="max_steps_exceeded",
                progress_notes=progress_notes,
            )
        if stream_error:
            return WorkerRunResult(
                status="failed",
                summary=f"Codex 流读取失败：{stream_error}",
                report_markdown="\n\n".join(messages),
                session_ref=thread_id,
                steps_used=steps,
                driver="codex",
                model=profile.model,
                error=stream_error,
                progress_notes=progress_notes,
            )
        if proc.returncode not in (0, None):
            err_text = redact_secrets(b"".join(stderr_chunks).decode("utf-8", errors="replace")).strip()[:400]
            return WorkerRunResult(
                status="failed",
                summary=f"Codex 执行器异常退出（code={proc.returncode}）",
                report_markdown="\n\n".join(messages),
                session_ref=thread_id,
                steps_used=steps,
                driver="codex",
                model=profile.model,
                error=err_text or f"exit_{proc.returncode}",
                progress_notes=progress_notes,
            )

        final_text = messages[-1] if messages else ""
        return parse_worker_output(
            final_text,
            machine_name=machine.machine,
            driver="codex",
            model=profile.model,
            session_ref=thread_id,
            steps_used=steps,
            progress_notes=progress_notes,
        )


class AcpDriver:
    """通过 ACP stdio JSON-RPC 驱动 CLI，支持选择模型和实时进度。"""

    def __init__(self, binary: str | None = None):
        self.binary = binary

    async def run(
        self,
        *,
        prompt: str,
        machine: Machine,
        profile: ModelProfile,
        budget: WorkerBudget,
        cwd: str,
        on_progress: ProgressCallback | None = None,
        allow_writes: bool = False,
    ) -> WorkerRunResult:
        remote = machine.transport == "ssh"
        binary = profile.binary or self.binary
        if binary is None and profile.driver == "agy_acp":
            binary = "agy" if remote else shutil.which("agy") or str(Path.home() / ".local/bin/agy")
        if not binary:
            return WorkerRunResult(status="failed", summary="未配置 ACP 可执行文件",
                                   driver=profile.driver, model=profile.model, error="binary_missing")
        env = _worker_env(local=not remote, extra_env=profile.extra_env)
        if not remote:
            binary = shutil.which(binary, path=env.get("PATH")) or binary
            if profile.strip_ssh_env or profile.driver == "agy_acp":
                for ssh_var in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"):
                    env.pop(ssh_var, None)
        argv = [binary, *(profile.args or ["acp"])]
        if remote:
            argv = _wrap_ssh_argv(machine, argv)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=env,
                start_new_session=True,
                limit=4 * 1024 * 1024,
            )
        except (OSError, ValueError) as exc:
            return WorkerRunResult(status="failed", summary="ACP 进程无法启动",
                                   driver=profile.driver, model=profile.model, error=type(exc).__name__)
        assert proc.stdin is not None and proc.stdout is not None

        next_id = 1
        session_id: str | None = None
        chunks: list[str] = []
        progress_notes: list[str] = []
        steps = 0

        async def send_rpc(method: str, params: dict[str, Any]) -> int:
            nonlocal next_id
            req_id = next_id
            next_id += 1
            payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
            proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            await proc.stdin.drain()
            return req_id

        async def read_until_response(target_id: int) -> dict[str, Any]:
            nonlocal steps
            while True:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    raise RuntimeError("ACP 进程提前关闭输出流")
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("id") == target_id and ("result" in msg or "error" in msg):
                    return msg
                if msg.get("method") == "session/update":
                    update = (msg.get("params") or {}).get("update") or {}
                    kind = update.get("sessionUpdate")
                    if kind == "agent_message_chunk":
                        content = update.get("content") or {}
                        if content.get("type") == "text" and isinstance(content.get("text"), str):
                            chunks.append(content["text"])
                    elif kind == "tool_call":
                        steps += 1
                        title = redact_secrets(str(update.get("title") or update.get("kind") or "工具调用"))[:80]
                        note = f"ACP 第 {steps} 步：{title}"
                        progress_notes.append(note)
                        await _emit_progress(on_progress, steps, note)
                        if budget.max_steps is not None and steps >= budget.max_steps:
                            raise StopAsyncIteration("max_steps_exceeded")
                    elif kind == "agent_thought_chunk" and not progress_notes:
                        note = f"ACP（{profile.model}）正在梳理内容"
                        progress_notes.append(note)
                        await _emit_progress(on_progress, steps, note)
                elif "id" in msg and "method" in msg:
                    reply = {"jsonrpc": "2.0", "id": msg["id"]}
                    if msg["method"] == "session/request_permission":
                        outcome = {"outcome": "cancelled"}
                        if allow_writes:
                            options = (msg.get("params") or {}).get("options") or []
                            for option in options:
                                if (isinstance(option, dict) and str(option.get("kind", "")).startswith("allow")
                                        and "optionId" in option):
                                    outcome = {"outcome": "selected", "optionId": option["optionId"]}
                                    break
                        reply["result"] = {"outcome": outcome}
                    else:
                        reply["error"] = {"code": -32601, "message": "Method not found"}
                    proc.stdin.write((json.dumps(reply) + "\n").encode("utf-8"))
                    await proc.stdin.drain()

        timed_out = False
        exceeded = False
        completed = False
        err_msg: str | None = None
        try:
            async with asyncio.timeout(budget.timeout_s) if budget.timeout_s is not None else nullcontext():
                init_id = await send_rpc("initialize", {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "hypo-agent-worker", "version": "0.1.0"},
                })
                init_resp = await read_until_response(init_id)
                if "error" in init_resp:
                    raise RuntimeError(str(init_resp["error"]))

                new_id = await send_rpc("session/new", {"cwd": cwd, "mcpServers": []})
                new_resp = await read_until_response(new_id)
                if "error" in new_resp:
                    raise RuntimeError(str(new_resp["error"]))
                result_obj = new_resp.get("result") or {}
                session_id = result_obj.get("sessionId")
                if not session_id:
                    raise RuntimeError("ACP session/new 未返回 sessionId")

                note = f"已建立 ACP 会话（{profile.model}）"
                progress_notes.append(note)
                await _emit_progress(on_progress, steps, note)

                # 按支持情况设置模型和思考强度（不同版本方法名可能是 session/set_model 或 session/set_config_option）
                for method, params in (
                    ("session/set_model", {"sessionId": session_id, "modelId": profile.model}),
                    ("session/set_config_option", {"sessionId": session_id, "configId": "model", "value": profile.model}),
                ):
                    set_id = await send_rpc(method, params)
                    set_resp = await read_until_response(set_id)
                    if "result" in set_resp:
                        break
                else:
                    current_model = (result_obj.get("models") or {}).get("currentModelId")
                    config_options = result_obj.get("configOptions") or []
                    if current_model != profile.model and not any(
                        isinstance(option, dict) and option.get("category") == "model"
                        and option.get("currentValue") == profile.model
                        for option in config_options
                    ):
                        raise RuntimeError("ACP 未确认所选模型")
                if profile.reasoning_effort:
                    eff_id = await send_rpc(
                        "session/set_config_option",
                        {"sessionId": session_id, "configId": "thought_level", "value": profile.reasoning_effort},
                    )
                    await read_until_response(eff_id)

                prompt_id = await send_rpc(
                    "session/prompt",
                    {"sessionId": session_id, "prompt": [{"type": "text", "text": prompt}]},
                )
                prompt_resp = await read_until_response(prompt_id)
                if "error" in prompt_resp:
                    raise RuntimeError(str(prompt_resp["error"]))
                completed = True
        except TimeoutError:
            timed_out = True
        except StopAsyncIteration:
            exceeded = True
        except Exception as exc:
            err_msg = str(exc)
        finally:
            try:
                proc.stdin.close()
            except OSError as exc:
                log.warning("关闭 ACP 输入流失败（%s）", type(exc).__name__)
            await _terminate_proc(proc, force_group=not completed)

        if timed_out:
            return WorkerRunResult(
                status="timed_out",
                summary=f"ACP 执行超时（{budget.timeout_s} 秒）",
                report_markdown="".join(chunks),
                session_ref=session_id,
                steps_used=steps,
                driver=profile.driver,
                model=profile.model,
                error="timeout",
                progress_notes=progress_notes,
            )
        if exceeded:
            return WorkerRunResult(
                status="timed_out",
                summary=f"ACP 达到步数上限（{budget.max_steps} 步）",
                report_markdown="".join(chunks),
                session_ref=session_id,
                steps_used=steps,
                driver=profile.driver,
                model=profile.model,
                error="max_steps_exceeded",
                progress_notes=progress_notes,
            )
        if err_msg:
            return WorkerRunResult(
                status="failed",
                summary=f"ACP 调用失败：{err_msg}",
                report_markdown="".join(chunks),
                session_ref=session_id,
                steps_used=steps,
                driver=profile.driver,
                model=profile.model,
                error=err_msg,
                progress_notes=progress_notes,
            )

        return parse_worker_output(
            "".join(chunks),
            machine_name=machine.machine,
            driver=profile.driver,
            model=profile.model,
            session_ref=session_id,
            steps_used=steps,
            progress_notes=progress_notes,
        )


AgyAcpDriver = AcpDriver


class ZCodeDriver:
    """通过 ZCode CLI 执行任务并读取最终 JSON 报告。"""

    def __init__(self, binary: str | None = None):
        self.binary = binary or shutil.which("zcode") or "zcode"

    def build_argv(self, *, machine: Machine, profile: ModelProfile, prompt: str) -> list[str]:
        remote = machine.transport == "ssh"
        binary = profile.binary or ("zcode" if remote else self.binary)
        argv = [binary, "--model", profile.model, "--mode", "yolo", "--json", "--prompt", prompt]
        return _wrap_ssh_argv(machine, argv) if remote else argv

    async def run(
        self, *, prompt: str, machine: Machine, profile: ModelProfile, budget: WorkerBudget, cwd: str,
        on_progress: ProgressCallback | None = None,
    ) -> WorkerRunResult:
        argv = self.build_argv(machine=machine, profile=profile, prompt=prompt)
        local = machine.transport != "ssh"
        env = _worker_env(local=local, extra_env=profile.extra_env)
        if local and profile.provider_config_file:
            env["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"] = str(Path(profile.provider_config_file).expanduser())
        proc = None
        output = None
        completed = False
        try:
            async with asyncio.timeout(budget.timeout_s) if budget.timeout_s is not None else nullcontext():
                proc = await asyncio.create_subprocess_exec(
                    *argv, cwd=cwd if local else None, env=env, start_new_session=True,
                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                output = asyncio.create_task(proc.communicate())
                await _emit_progress(on_progress, 0, "ZCode 正在执行任务")
                stdout, _ = await asyncio.shield(output)
                completed = True
        except TimeoutError:
            return WorkerRunResult(status="timed_out", summary=f"ZCode 执行超时（{budget.timeout_s} 秒）",
                                   driver="zcode", model=profile.model, error="timeout")
        except (OSError, ValueError) as exc:
            return WorkerRunResult(status="failed", summary="ZCode 进程调用失败",
                                   driver="zcode", model=profile.model, error=type(exc).__name__)
        finally:
            if proc is not None:
                await _terminate_proc(proc, force_group=not completed)
            if output is not None:
                if not output.done():
                    output.cancel()
                await asyncio.gather(output, return_exceptions=True)
        if proc.returncode:
            return WorkerRunResult(status="failed", summary=f"ZCode 执行失败（退出码 {proc.returncode}）",
                                   driver="zcode", model=profile.model, error=f"exit_{proc.returncode}")

        raw = stdout.decode("utf-8", errors="replace")
        response = raw
        session_id = None
        decoder = json.JSONDecoder()
        cursor = 0
        while (start := raw.find("{", cursor)) >= 0:
            try:
                value, cursor = decoder.raw_decode(raw, start)
            except ValueError:
                cursor = start + 1
                continue
            if isinstance(value.get("response"), str):
                response = value["response"]
            if isinstance(value.get("session_id"), str):
                session_id = value["session_id"]
        return parse_worker_output(response, machine_name=machine.machine, driver="zcode",
                                   model=profile.model, session_ref=session_id)


class PiWorkerDriver:
    """Run one Pi session and relay its newline-delimited progress to Core."""

    def __init__(self, client):
        self.client = client

    ERROR_SUMMARIES = {
        "rate_limited": "Pi 模型服务限流（429）",
        "upstream_unavailable": "Pi 模型服务暂不可用（503）",
        "upstream_timeout": "Pi 模型服务请求超时",
        "upstream_network": "Pi 模型服务网络连接中断",
        "upstream_auth": "Pi 模型服务鉴权失败",
        "model_unavailable": "Pi Host 未配置所选模型",
        "interrupted": "Pi 员工执行被中断",
        "inference_failed": "Pi 模型未完成推理",
        "worker_failed": "Pi Host 执行员工任务失败",
    }
    ERROR_PATTERNS = {
        "rate_limited": r"\b429\b|rate.limit|限流",
        "upstream_unavailable": r"\b503\b|service unavailable|overloaded",
        "upstream_timeout": r"\b(?:408|504)\b|timeout|timed out|超时",
        "upstream_network": r"(?:^|:\s*)eof\b|econnreset|econnrefused|etimedout|socket hang up|connection closed|broken pipe|网络中断",
        "upstream_auth": r"\b(?:401|403)\b|unauthorized|authentication|鉴权",
    }

    @classmethod
    def error_code(cls, event):
        for key in ("error", "summary", "reason"):
            value = event.get(key)
            if not isinstance(value, str):
                continue
            if value in cls.ERROR_SUMMARIES:
                return value
            for code, pattern in cls.ERROR_PATTERNS.items():
                if re.search(pattern, value[:500], re.IGNORECASE):
                    return code
        return "worker_failed"

    async def run(self, *, prompt, machine, profile, budget, mode, on_progress, owner_context=False):
        import httpx

        model = profile.model
        details = {"driver": "pi_worker", "model": model}
        if self.client is None:
            return WorkerRunResult(status="failed", summary="未配置 Pi Host", **details)
        wire_mode = "office_write" if mode == "office_write" else "readonly"
        request = {
            "prompt": prompt, "mode": wire_mode, "model": model, "max_steps": budget.max_steps,
            "timeout_s": budget.timeout_s, "owner_context": owner_context,
        }
        if profile.reasoning_effort:
            request["thinking_level"] = profile.reasoning_effort
        if machine.workspace:
            request["input_dir"] = str(Path(machine.workspace).expanduser().resolve())
        try:
            seconds = budget.timeout_s
            stream_timeout = httpx.Timeout(None if seconds is None else seconds + 3, connect=10.0)
            async with asyncio.timeout(seconds + 5) if seconds is not None else nullcontext():
                async with self.client.new_http(short_lived=True) as http, http.stream(
                        "POST", "/v1/workers/run", json=request, headers=self.client.headers(),
                        timeout=stream_timeout) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        event = json.loads(line)
                        if event.get("type") == "progress":
                            await _emit_progress(on_progress, int(event["step"]), str(event["note"]))
                        elif event.get("type") == "result":
                            steps = int(event["steps"])
                            status = event["status"]
                            if status == "done":
                                return parse_worker_output(event["text"], machine_name=machine.machine,
                                    steps_used=steps, **details)
                            if status == "timed_out":
                                return WorkerRunResult(status="timed_out", summary="Pi 员工已达到步数或时间限制",
                                    report_markdown=redact_secrets((event.get("text") or "").strip()),
                                    steps_used=steps, **details)
                            if status == "failed":
                                reason = self.error_code(event)
                                return WorkerRunResult(status="failed", summary=self.ERROR_SUMMARIES[reason],
                                                       error=reason, steps_used=steps, **details)
                            raise ValueError("unknown worker status")
        except (TimeoutError, httpx.TimeoutException) as exc:
            return WorkerRunResult(status="timed_out", summary="等待 Pi 员工超时", error=type(exc).__name__, **details)
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            return WorkerRunResult(status="failed", summary=f"Pi Host 拒绝执行（HTTP {status}）",
                                   error=f"http_{status}", **details)
        except (AgentError, httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
            reason = type(exc).__name__
            log.warning("Pi Worker stream failed", extra={"error_type": reason})
            return WorkerRunResult(status="failed", summary=f"Pi 员工请求失败（{reason}）", error=reason, **details)
        return WorkerRunResult(status="failed", summary="Pi 员工流已结束，缺少结果", error="missing_result", **details)
