"""Git, Codex full-access runner, hypo-exp reporting rules, and board helpers for idle jobs."""
import asyncio
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.parse import urlparse

from hypo_agent.config.models import LlmProviderConfig
from hypo_agent.gate.secrets import redact_secrets
from .idle_tasks_doc import _headings


HYPO_EXP_REPORT_RULES = (
    "汇报必须严格遵循 Hypo-Expression（hypo-exp）沟通与技术汇报规范：\n"
    "1. 先定性再说结论：开头一句话定性结果（如「已修好测通，建议直接合并」「阶段推进中，暂不合并」「发现 N 项真问题」），"
    "绝不让读者从日志或文件目录里自己猜结果。\n"
    "2. 说人话讲实际影响：把代码位置翻译成使用者会遇到的真实现象、不修会出什么后果、改了什么、改动代价与值不值得合并；"
    "禁止只报空洞标题不给具体文件、问题内容和后果。\n"
    "3. 剥离工程日志体与 AI 黑话：不要堆砌一长串命令行、退出码、commit hash、worktree 路径播报或内部错误码，"
    "不要写「尚不能保证」「部署前需本人签核」「基于提供的代码片段」「为避免夸大」这类防御性套话。\n"
    "4. 先划误报、禁复读已知项：先核实并过滤假阳性、纯风格建议以及 STATUS.md / BOARD.md 里已经记录过的待办或往期条目；"
    "只汇报经代码核实的真问题，标明 [P0] / [P1] / [P2]。\n"
    "5. 结尾给明确拍板选项：给出清晰的「要不要合并上线 / 要不要转告对方 / 下一步建议」，让读者手机上一屏读完即可直接拍板。\n"
)


class GitError(RuntimeError):
    pass


class CodexRunnerError(RuntimeError):
    pass


Runner = Callable[[list[str], Path, str, int | None], Awaitable[str]]


def git_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return {**env, "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_OPTIONAL_LOCKS": "0",
            "GIT_NO_REPLACE_OBJECTS": "1"}


def git(repo: Path, *args: str, diff_may_differ: bool = False, timeout: int = 60) -> str:
    try:
        result = subprocess.run(
            ("git", "--literal-pathspecs", "-C", str(repo), "-c", "core.hooksPath=/dev/null",
             "-c", "core.fsmonitor=false", *args),
            env=git_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout, check=False,
        )
        if result.returncode != 0 and not (diff_may_differ and result.returncode == 1):
            err = redact_secrets(result.stderr.decode("utf-8", errors="replace").strip())[:300]
            raise GitError(f"git_{args[0]}_failed" + (f": {err}" if err else ""))
    except (OSError, subprocess.SubprocessError):
        raise GitError(f"git_{args[0]}_failed") from None
    return os.fsdecode(result.stdout)


def codex_provider_routing(
    provider_id: str,
    provider: LlmProviderConfig | None,
) -> tuple[list[str], dict[str, str]]:
    """Build explicit Codex CLI provider routing flags and child env."""
    env = os.environ.copy()
    if provider is None:
        return [], env
    for key, value in (provider.extra_env or {}).items():
        env[str(key)] = str(value)
    if provider.proxy_url:
        for proxy_var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            env[proxy_var] = provider.proxy_url
    config_args: list[str] = []
    if provider.base_url:
        base_url = provider.base_url.rstrip("/")
        host = (urlparse(base_url).hostname or "").strip().lower()
        if host in {"127.0.0.1", "localhost", "::1"}:
            for no_proxy_var in ("NO_PROXY", "no_proxy"):
                existing = [item.strip() for item in env.get(no_proxy_var, "").split(",") if item.strip()]
                if host not in existing:
                    existing.append(host)
                env[no_proxy_var] = ",".join(existing)
        api_key = env.get(provider.api_key_env or "") if provider.api_key_env else None
        if not api_key and provider.api_key_file:
            try:
                api_key = Path(provider.api_key_file).expanduser().read_text(encoding="utf-8").strip()
            except (OSError, UnicodeError) as exc:
                raise CodexRunnerError(f"provider_api_key_unavailable ({provider_id}): {exc}") from None
        if (provider.api_key_env or provider.api_key_file) and not api_key:
            raise CodexRunnerError(f"provider_api_key_unavailable ({provider_id})")
        route_name = re.sub(r"[^A-Za-z0-9_]", "_", provider_id or "idle_selected") or "idle_selected"
        config_args.extend([
            "-c", f"model_provider={json.dumps(route_name)}",
            "-c", f"model_providers.{route_name}.name={json.dumps(route_name)}",
            "-c", f"model_providers.{route_name}.base_url={json.dumps(base_url)}",
            "-c", f'model_providers.{route_name}.wire_api="responses"',
        ])
        if api_key:
            env["HYPO_IDLE_CODEX_API_KEY"] = api_key
            config_args.extend(["-c", f'model_providers.{route_name}.env_key="HYPO_IDLE_CODEX_API_KEY"'])
            excluded = ["HYPO_IDLE_CODEX_API_KEY", *([provider.api_key_env] if provider.api_key_env else [])]
            config_args.extend(["-c", f"shell_environment_policy.exclude={json.dumps(excluded)}"])
    return config_args, env


async def run_codex_bypass(
    argv: list[str],
    cwd: Path,
    prompt: str,
    timeout_s: int | None,
    *,
    env: dict[str, str] | None = None,
) -> str:
    """Run Codex CLI with full permissions (--dangerously-bypass-approvals-and-sandbox) and preserve real stderr."""
    env = env if env is not None else os.environ.copy()
    api_key = env.get("HYPO_IDLE_CODEX_API_KEY")

    def safe_output(raw: bytes) -> str:
        output = raw.decode("utf-8", errors="replace")
        return output.replace(api_key, "[已隐藏密钥]") if api_key else output

    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=cwd, env=env,
        start_new_session=True,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        try:
            async with asyncio.timeout(timeout_s) if timeout_s is not None else nullcontext():
                stdout, stderr = await proc.communicate(prompt.encode("utf-8"))
        except TimeoutError:
            if timeout_s is None:
                raise
            raise TimeoutError(f"Codex 执行超过 {timeout_s} 秒") from None
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if proc.returncode is None:
            await proc.wait()
    if proc.returncode:
        err_tail = redact_secrets(safe_output(stderr).strip())[-600:]
        detail = f": {err_tail}" if err_tail else ""
        raise CodexRunnerError(f"codex_exit_{proc.returncode}{detail}")
    return safe_output(stdout)


async def run_idle_codex(
    binary: str,
    model_spec: str,
    providers: dict[str, LlmProviderConfig],
    cwd: Path,
    prompt: str,
    timeout_s: int | None,
    *,
    output_file: Path | None = None,
    runner: Runner | None = None,
) -> str:
    provider_id, _, model = model_spec.partition("/")
    if not model or provider_id not in providers:
        raise CodexRunnerError(f"未配置 Codex 模型 {model_spec}")
    routing, env = codex_provider_routing(provider_id, providers[provider_id])
    argv = [
        binary, "exec", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox",
        *routing, "--ignore-user-config", "--disable", "plugins", "--disable", "hooks",
        "--ephemeral", "--color", "never", "--model", model,
    ]
    with TemporaryDirectory(prefix="hypo-idle-codex-home-") as home:
        api_key = env.get("HYPO_IDLE_CODEX_API_KEY")
        if api_key:
            env["CODEX_HOME"] = home
        last_message = Path(home) / "last-message"
        if output_file is not None:
            argv.extend(("--output-last-message", str(last_message)))
        argv.append("-")
        try:
            if runner is not None:
                return await runner(argv, cwd, prompt, timeout_s)
            return await run_codex_bypass(argv, cwd, prompt, timeout_s, env=env)
        finally:
            if output_file is not None and last_message.is_file():
                report = last_message.read_text(encoding="utf-8", errors="replace")
                if api_key:
                    report = report.replace(api_key, "[已隐藏密钥]")
                output_file.write_text(redact_secrets(report), encoding="utf-8")


def extract_json_object(raw: str) -> dict:
    """Parse a JSON object from raw model output (plain JSON or fenced ```json block)."""
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    matches = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    for block in reversed(matches):
        try:
            parsed = json.loads(block)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            continue
    start = text.rfind("{")
    while start != -1:
        try:
            parsed = json.loads(text[start:])
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
        start = text.rfind("{", 0, start)
    return {}


def safe_repo_path(relative: str) -> bool:
    path = Path(relative)
    if not path.parts or path.is_absolute():
        return False
    parts = [part.casefold() for part in path.parts]
    return not (
        {"..", ".git", "data-real"}.intersection(parts)
        or _credential_filename(parts[-1])
    )


def _credential_filename(name: str) -> bool:
    return (
        name.endswith((".pem", ".key", ".p12", ".pfx", ".kdbx", ".db", ".sqlite", ".sqlite3",
                       ".sqlite-wal", ".sqlite-shm", ".sqlite3-wal", ".sqlite3-shm", ".db-wal", ".db-shm"))
        or name == ".env"
        or (name.startswith(".env.") and not name.endswith((".example", ".sample", ".template")))
        or name in {"id_rsa", "id_rsa.pub", "id_ed25519", "id_ecdsa", "credentials",
                    "credentials.json", "credentials.yaml", "credentials.yml", "credentials.toml",
                    "secrets.yml", "secrets.yaml", "secrets.json", "secrets.toml"}
    )


_BOARD_HEADER = "# 协作板：给正在干活的 Agent 看\n\n## 正在改\n\n## 留言\n"


def _normalize_title(text: str) -> str:
    return re.sub(r"[\s`*_.,，。：:；;（）()\[\]【】\-]+", "", text).casefold()


def board_has_similar_title(original: str, title: str) -> bool:
    if not title:
        return False
    if title in original:
        return True
    norm_title = _normalize_title(title)
    if len(norm_title) < 6:
        return False
    for line in original.splitlines():
        norm_line = _normalize_title(line)
        if norm_title in norm_line:
            return True
        if "闲时审计" in line or line.lstrip().startswith("- [P"):
            # Overlap check for paraphrased duplicate titles
            bold = re.search(r"\*\*(.+?)\*\*", line)
            if bold:
                existing = _normalize_title(bold.group(1))
                if existing and (existing in norm_title or norm_title in existing):
                    return True
    return False


def append_board_notes(
    repo: Path, notes: list[tuple[str, str]], *, create: bool, check_status: bool = False,
) -> list[str]:
    """Insert new notes in 留言 while preserving existing text and permissions."""
    path = repo / "BOARD.md"
    fd = os.open(repo, os.O_RDONLY | os.O_DIRECTORY)
    pending = None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            info = path.lstat()
        except FileNotFoundError:
            if not create:
                return []
            info = None
            original, mode = _BOARD_HEADER, 0o644
        else:
            if not stat.S_ISREG(info.st_mode):
                raise OSError("board_not_regular_file")
            original, mode = path.read_bytes().decode("utf-8"), stat.S_IMODE(info.st_mode)

        known = original
        if check_status:
            known += "\n" + read_repo_note(repo, "STATUS.md")
        titles, lines_to_add = [], []
        for title, line in notes:
            title = redact_secrets(title)
            if not board_has_similar_title(known, title) and not board_has_similar_title("\n".join(lines_to_add), title):
                titles.append(title)
                lines_to_add.append(redact_secrets(line))
        if not lines_to_add:
            return []

        newline = "\r\n" if "\r\n" in original else "\n"
        lines = original.splitlines(keepends=True)
        headings = list(_headings(lines))
        for i, (_, heading) in enumerate(headings):
            if heading == "留言":
                end = headings[i + 1][0] if i + 1 < len(headings) else len(lines)
                prefix, suffix = "".join(lines[:end]), "".join(lines[end:])
                break
        else:
            prefix, suffix = original, ""
            if prefix and not prefix.endswith(newline * 2):
                prefix += newline if prefix.endswith(newline) else newline * 2
            prefix += "## 留言" + newline
        if not prefix.endswith(newline * 2):
            prefix += newline if prefix.endswith(newline) else newline * 2
        updated = prefix + newline.join(lines_to_add) + newline + (newline + suffix if suffix else "")

        with NamedTemporaryFile(dir=repo, mode="wb", delete=False) as output:
            pending = Path(output.name)
            output.write(updated.encode("utf-8"))
            output.flush()
            os.fchmod(output.fileno(), mode)
            os.fsync(output.fileno())
        try:
            latest = path.lstat()
        except FileNotFoundError:
            latest = None
        if ((latest is None) != (info is None)
                or (info is not None and (latest.st_ino, latest.st_ctime_ns) != (info.st_ino, info.st_ctime_ns))):
            raise OSError("board_changed_during_update")
        os.replace(pending, path)
        os.fsync(fd)
        return titles
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)
        os.close(fd)


def read_repo_note(repo: Path, name: str) -> str:
    try:
        fd = os.open(repo / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return ""
    with os.fdopen(fd, encoding="utf-8") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise OSError(f"{name} 不是常规文件")
        return source.read()
