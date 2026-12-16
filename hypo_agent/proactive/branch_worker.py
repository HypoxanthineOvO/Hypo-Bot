"""Run idle engineering tasks in persistent full-access clones and deliver merge-ready branches."""
import asyncio
from dataclasses import dataclass
from datetime import datetime
import logging
from pathlib import Path
import re

from hypo_agent.proactive.works_client.config import ID_PATTERN
from hypo_agent.config.models import IdleSchedulerConfig, IdleTaskSpec, LlmProviderConfig
from hypo_agent.shared.secrets import redact_secrets
from .repo_support import (
    CodexRunnerError,
    GitError,
    HYPO_EXP_REPORT_RULES,
    Runner,
    extract_json_object,
    git,
    run_idle_codex,
    safe_repo_path,
)

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class BranchResult:
    status: str
    report: str
    branch: str = ""
    commit: str = ""
    worktree: str | None = None
    failures: tuple[str, ...] = ()
    verdict: str = ""
    decision: str = ""


class BranchWorkerCancelled(asyncio.CancelledError):
    def __init__(self, result: BranchResult):
        super().__init__("idle_branch_worker_cancelled")
        self.result = result


@dataclass(frozen=True)
class Worktree:
    repo: Path
    path: Path
    branch: str
    original_head: str
    base: str
    reused: bool = False

    @property
    def ref(self) -> str:
        return f"refs/heads/{self.branch}"


class WorkerError(RuntimeError):
    pass


def supports_branch_worker_model(model_spec: str, providers: dict[str, LlmProviderConfig]) -> bool:
    provider_id, _, model = model_spec.partition("/")
    provider = providers.get(provider_id)
    if not model.strip() or not provider or provider.kind != "openai_compat":
        return False
    if provider.binary:
        return Path(provider.binary).name == "codex"
    return provider_id == "codex_cpa"


def _sync_extra_remotes(repo: Path, clone_path: Path) -> None:
    """Copy non-origin remotes (such as upstream) from source repo so upstream sync can fetch directly."""
    try:
        remotes = [name.strip() for name in git(repo, "remote").splitlines() if name.strip() and name.strip() != "origin"]
    except GitError:
        return
    for name in remotes:
        try:
            url = git(repo, "remote", "get-url", name).strip()
            if not url:
                continue
            existing = [r.strip() for r in git(clone_path, "remote").splitlines() if r.strip()]
            if name in existing:
                git(clone_path, "remote", "set-url", name, url)
            else:
                git(clone_path, "remote", "add", name, url)
        except GitError:
            continue


def _resume_base(path: Path, base: str) -> str:
    base_ref = "refs/remotes/origin/idle-base"
    git(path, "fetch", "--no-tags", "origin", f"+{base}:{base_ref}")
    common = git(path, "merge-base", "HEAD", base_ref, diff_may_differ=True).strip()
    return common or git(path, "rev-parse", "HEAD").strip()


def _prepare(task: IdleTaskSpec, config: IdleSchedulerConfig, now: datetime, *, preserve_existing: bool = False) -> Worktree:
    id_pattern = r"audit-[^/]+" if preserve_existing else ID_PATTERN
    if not task.repo_path or not re.fullmatch(id_pattern, task.id):
        raise WorkerError("任务缺少仓库路径或 task_id 不合法")
    repo = Path(task.repo_path).expanduser().resolve()
    if not repo.is_dir():
        raise WorkerError(f"仓库目录不存在：{repo}")
    if not (repo / ".git").exists():
        raise WorkerError(f"目标路径不是 Git 仓库：{repo}")
    try:
        top = Path(git(repo, "rev-parse", "--show-toplevel").rstrip("\n")).resolve()
    except GitError:
        raise WorkerError(f"无法读取 Git 仓库根目录：{repo}") from None
    if top != repo:
        raise WorkerError(f"任务路径不是仓库根目录：{repo}")

    head = git(repo, "rev-parse", "--verify", "HEAD^{commit}").strip()
    base = git(repo, "rev-parse", "--verify", "--end-of-options", f"{task.branch_base or 'HEAD'}^{{commit}}").strip()
    branch = f"{config.prototype_branch_prefix}/{task.id}"
    git(repo, "check-ref-format", f"refs/heads/{branch}")

    root = Path(config.prototype_worktree_root).expanduser().resolve()
    if root.is_relative_to(repo):
        raise WorkerError("独立工作目录不能放在目标仓库内部")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = root / task.id

    if path.exists() or path.is_symlink():
        try:
            current = git(path, "branch", "--show-current").strip()
            reuse = current == branch and (
                not path.is_symlink()
                and Path(git(path, "rev-parse", "--show-toplevel").strip()).resolve() == path
                and Path(git(path, "remote", "get-url", "origin").strip()).resolve() == repo
            )
        except GitError:
            reuse = False
        if reuse:
            _sync_extra_remotes(repo, path)
            return Worktree(repo, path, branch, head, _resume_base(path, base), reused=True)
        raise WorkerError(f"已有目录与仓库或分支不符，保留现场 {path}")

    path.mkdir(mode=0o700)
    try:
        git(repo, "clone", "--local", "--no-hardlinks", "--dissociate", "--no-checkout", "--", str(repo), str(path))
        for field in ("user.name", "user.email"):
            try:
                value = git(repo, "config", "--get", field).rstrip("\n")
            except GitError:
                continue
            git(path, "config", "--local", field, value)
        _sync_extra_remotes(repo, path)

        has_existing_branch = False
        try:
            git(repo, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")
            has_existing_branch = True
        except GitError:
            pass
        if has_existing_branch:
            git(path, "fetch", "origin", f"refs/heads/{branch}:refs/heads/{branch}")
            git(path, "switch", branch)
            return Worktree(repo, path, branch, head, _resume_base(path, base), reused=True)

        git(path, "switch", "-c", branch, base)
    except (GitError, OSError) as exc:
        try:
            path.rmdir()  # Only removes the empty directory created above.
        except OSError as cleanup:
            raise WorkerError(f"独立目录初始化失败，保留现场 {path}。{exc}。{cleanup}") from exc
        raise WorkerError(f"独立目录初始化失败。{exc}") from exc
    return Worktree(repo, path, branch, head, base, reused=False)


def _prompt(task: IdleTaskSpec, worktree: Worktree) -> str:
    resume_note = (
        f"当前工作目录已续接持续分支 `{worktree.branch}` 上的既有进度：请先看 `git log -5 --oneline` 和 `git status`，"
        "在已有进度上继续做完并收口，不要从零重写或丢弃已完成的有效改动。\n"
        if worktree.reused else
        f"当前工作目录位于独立持续分支 `{worktree.branch}`，可直接按完整可合并交付标准实现，不要只写孤立纯函数雏形。\n"
    )
    return (
        f"你正在以最高权限（无沙盒限制，可联网、可访问本机依赖与测试环境）在独立分支 `{worktree.branch}` 完成以下工程任务。\n"
        f"{resume_note}"
        "执行要求：\n"
        "1. 目标是交付**真正接通、跑通测试、可直接评估合并上线**的完整成果，而不是只留一个没接主链路的纯函数原型。\n"
        "2. 可以在当前独立分支正常 `git add` 和 `git commit` 保存清晰的阶段提交；禁止 `git push`、切分支或修改 `main`/`launch`、"
        "禁止重启线上生产服务或修改生产数据库（如 core.db、生产 PostgreSQL）。\n"
        "3. 需要拉取上游更新时可直接 `git fetch upstream`；需要管理权限或只读查宿主机配置时，可通过 `passbridge env <ENTRY> --var ... -- <CMD>` 注入子进程，"
        "严禁输出、打印或提交任何明文凭据。\n"
        "4. 完整跑通相关单元测试与集成验证，若有真实失败项如实说明失败原因与影响，绝不隐藏报错或把未完成当已完成。\n\n"
        f"{HYPO_EXP_REPORT_RULES}\n"
        "最后请输出一个 JSON 对象（可放在 ```json ... ``` 中），字段如下：\n"
        '{\n'
        '  "verdict": "ready_to_merge | in_progress | blocked | no_change",\n'
        '  "headline": "1–2 句人话总结论，先定性再说做了什么、能不能合",\n'
        '  "changes": ["每条说明改了哪块真实功能、动了哪些关键文件"],\n'
        '  "verification": "实际验证结论（哪些真跑通了、还有什么没测到，不要贴一长串原始命令）",\n'
        '  "gaps": ["如尚未做完或有需要主人拍板的冲突点，逐条写清；做完了就留空数组"],\n'
        '  "merge_recommendation": "给主人的明确合并/上线建议",\n'
        '  "commit_message": "若还有未提交改动时的简洁提交说明",\n'
        '  "tests_passed": true,\n'
        '  "failed_tests": []\n'
        '}\n\n'
        f"任务标题：{redact_secrets(task.title)}\n"
        f"任务要求：\n{redact_secrets(task.prompt)}\n"
    )


def _status(path: Path) -> str:
    return git(path, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all")


def _branch_tip(worktree: Worktree) -> str:
    tip = git(worktree.path, "rev-parse", "--verify", worktree.ref).strip()
    git(worktree.path, "merge-base", "--is-ancestor", worktree.base, tip)
    return tip


def _import_branch(worktree: Worktree, tip: str, *baselines: str) -> None:
    # A fetch includes intermediate commits even if the tip later removed a file.
    paths = git(worktree.path, "log", "--format=", "--name-only", "-z", "--no-renames",
                "--diff-merges=first-parent", "--diff-filter=d", tip, "--not", *baselines, "--")
    for path in paths.split("\0"):
        if path and not safe_repo_path(path):
            raise WorkerError(f"提交包含敏感或越界路径 {path}，未导入分支，保留现场 {worktree.path}")
    git(worktree.repo, "fetch", "--no-tags", "--no-write-fetch-head", "--no-auto-maintenance",
        "--refmap=", str(worktree.path), f"{tip}:{worktree.ref}")


def _verdict_label(verdict: str, *, has_failures: bool) -> str:
    if has_failures or verdict == "blocked":
        return "执行受阻，需人工介入"
    if verdict == "ready_to_merge":
        return "已就绪，可直接评估合并"
    if verdict == "in_progress":
        return "阶段推进中（持续分支已保留进度，暂不合并）"
    if verdict == "no_change":
        return "无需改动"
    return "已完成部分工作，请核对下方结果"


def _finish(task: IdleTaskSpec, worktree: Worktree, reply: dict, raw_output: str, failures: list[str]) -> BranchResult:
    tip, branch, diff_stat = "", "", ""
    remaining: str | None = str(worktree.path)
    verdict = str(reply.get("verdict") or "").strip()
    headline = str(reply.get("headline") or reply.get("test_summary") or reply.get("summary") or "").strip()
    gaps = reply.get("gaps")
    gap_items = [str(v).strip() for v in gaps if str(v).strip()] if isinstance(gaps, list) else []
    if verdict == "blocked":
        failures.append(next(iter(gap_items), headline or "任务受阻，需人工决定后续处理"))
    elif verdict == "ready_to_merge":
        if reply.get("tests_passed") is False or reply.get("failed_tests"):
            failures.append("存在未通过的测试，不能标记为可直接合并")
        elif reply.get("tests_passed") is not True or not str(reply.get("verification") or "").strip():
            failures.append("缺少通过测试的结果，不能标记为可直接合并")
    elif verdict not in {"", "in_progress", "no_change"}:
        failures.append("无法识别分支交付状态")

    try:
        if git(worktree.path, "branch", "--show-current").strip() != worktree.branch:
            raise WorkerError(f"分支偏离预期（当前不在 {worktree.branch}），保留现场 {worktree.path}")
        tip = _branch_tip(worktree)
        try:
            rows = [row for row in _status(worktree.path).split("\0") if row]
            if any("U" in row[:2] or row[:2] in {"AA", "DD"} for row in rows):
                raise WorkerError(f"存在未解决的合并冲突，未自动提交或导入，保留现场 {worktree.path}")
            if any(not safe_repo_path(row[3:]) for row in rows if row[:2] not in {" D", "D "}):
                failures.append("工作树包含敏感或越界路径，未自动提交剩余改动")
            elif rows:
                if unstaged := [row[3:] for row in rows if row[1] != " "]:
                    git(worktree.path, "add", "-A", "--", *unstaged)
                if git(worktree.path, "diff", "--cached", "--name-only", "-z"):
                    raw_msg = reply.get("commit_message")
                    message = raw_msg.strip() if isinstance(raw_msg, str) else ""
                    git(worktree.path, "commit", "--no-gpg-sign", "-m", redact_secrets(message or f"idle: {task.title}")[:500])
                    tip = _branch_tip(worktree)
        except GitError as exc:
            failures.append(f"自动提交失败，保留现场 {worktree.path}。{exc}")

        if tip != worktree.base:
            _import_branch(worktree, tip, worktree.base)
            branch = worktree.branch
            diff_stat = git(
                worktree.path, "diff", "--stat", "--stat-count=15", "--no-ext-diff", "--no-textconv",
                worktree.base, tip,
            ).strip()
        elif not failures and verdict != "no_change":
            failures.append("执行结束但未产生任何代码改动或提交")
    except (GitError, WorkerError, OSError, ValueError) as exc:
        failures.append(str(exc))

    label = _verdict_label(verdict, has_failures=bool(failures))
    sections = [f"# {task.title}"]
    if headline:
        sections.append(f"**定性**：{label}。{headline}")
    else:
        sections.append(f"**定性**：{label}。")

    if branch:
        sections.append(f"**独立分支**：`{branch}`（仓库 `{worktree.repo.name}`）")
    elif failures:
        sections.append(f"当前进度留在 `{worktree.path}` 的 `{worktree.branch}` 分支。")

    changes = reply.get("changes")
    if isinstance(changes, list) and (items := [str(v).strip() for v in changes if str(v).strip()]):
        sections.append("**做了哪些改动**\n" + "\n".join(f"- {item}" for item in items))
    if diff_stat:
        sections.append(f"**改动文件概览**\n```text\n{redact_secrets(diff_stat)[:1500]}\n```")

    verification = str(reply.get("verification") or "").strip()
    if verification:
        sections.append(f"**验证情况**：{verification}")

    failed_list = [str(v).strip() for v in (reply.get("failed_tests") or []) if str(v).strip()] if isinstance(reply.get("failed_tests"), list) else []
    if failed_list:
        sections.append("**未通过项**\n" + "\n".join(f"- {item}" for item in failed_list))

    if gap_items:
        sections.append("**待拍板或剩余缺口**\n" + "\n".join(f"- {item}" for item in gap_items))

    merge_rec = str(reply.get("merge_recommendation") or "").strip()
    if merge_rec:
        sections.append(f"**合并建议**：{merge_rec}")

    if failures:
        sections.append("**执行异常**\n" + "\n".join(f"- {f}" for f in dict.fromkeys(failures)))
    if not reply and raw_output.strip():
        sections.append("**原始汇报**\n" + redact_secrets(raw_output.strip())[:2000])

    report = redact_secrets("\n\n".join(sections))
    decision = failures[0] if verdict == "blocked" else headline or merge_rec or verification
    return BranchResult(
        "failed" if failures else "done",
        report,
        branch,
        tip if branch else "",
        remaining,
        tuple(dict.fromkeys(map(redact_secrets, failures))),
        verdict,
        redact_secrets(decision),
    )


async def run_branch_worker(
    task: IdleTaskSpec, chosen: dict, config: IdleSchedulerConfig, now: datetime, *, runner: Runner | None = None,
    providers: dict[str, LlmProviderConfig],
) -> BranchResult:
    try:
        model_spec = chosen.get("model_spec") or ""
        if not supports_branch_worker_model(model_spec, providers):
            raise WorkerError(f"当前模型不支持分支开发执行器：{model_spec}")
        worktree = await asyncio.to_thread(_prepare, task, config, now)
    except (OSError, ValueError, RuntimeError, CodexRunnerError) as exc:
        detail = str(exc) if isinstance(exc, (GitError, WorkerError, CodexRunnerError)) else type(exc).__name__
        return BranchResult("failed", redact_secrets(f"# {task.title}\n\n**定性**：启动失败。{detail}"), failures=(detail,))

    failures: list[str] = []
    reply: dict = {}
    raw = ""
    try:
        raw = await run_idle_codex(
            config.prototype_codex_binary, model_spec, providers, worktree.path, _prompt(task, worktree),
            config.prototype_timeout_s, runner=runner,
        )
        reply = extract_json_object(raw)
        if not reply and raw.strip():
            failures.append("模型未按 JSON 格式返回结构化汇报，已附原始文本")
    except asyncio.CancelledError:
        failures.append("任务被中途取消")
        result = await asyncio.to_thread(_finish, task, worktree, reply, raw, failures)
        log.warning("Idle branch worker cancelled (retained branch: %s)", result.branch or "none")
        raise BranchWorkerCancelled(result) from None
    except TimeoutError:
        timeout = config.prototype_timeout_s
        reason = f"执行超过 {timeout} 秒超时" if timeout is not None else "执行器报告超时"
        failures.append(f"{reason}，当前进度已保留在持续分支")
    except (GitError, WorkerError, CodexRunnerError) as exc:
        failures.append(str(exc))
    except OSError as exc:
        failures.append(f"无法启动执行器：{exc}")
    except Exception as exc:
        log.warning("Idle branch worker failed (%s: %s)", type(exc).__name__, redact_secrets(str(exc)))
        failures.append(redact_secrets(f"执行异常：{type(exc).__name__}: {exc}"))
    return await asyncio.to_thread(_finish, task, worktree, reply, raw, failures)
