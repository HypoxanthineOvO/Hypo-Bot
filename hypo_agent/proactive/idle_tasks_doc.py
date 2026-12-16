"""Read and update the human-editable idle task list."""

from dataclasses import dataclass
import fcntl
from hashlib import sha1
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from typing import Callable, TypeVar

from pydantic import ValidationError

from hypo_agent.proactive.works_client.config import ID_PATTERN
from hypo_agent.config.models import IdleTaskSpec

DEFAULT_PREAMBLE = """# 闲时任务清单

用 `## [x] 标题` 启用任务，用 `## [ ] 标题` 停用任务。标题下可选填元信息，空一行后的正文是任务提示词，保存即生效。
二级标题用于分隔任务，正文中的小标题可用三级标题。
常用字段为 `id`、`kind`、`approval`、`cooldown_hours`、`required_pools` 和 `pool_strategy`。
`execution_mode` 可选 `readonly`、`branch_worker` 或 `classmate_audit`。

"""

_HEADING = re.compile(r"^##[ \t]+(.*?)\s*$")
_CHECKBOX = re.compile(r"^\[([xX ])\](?:[ \t]+|$)")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_METADATA = re.compile(r"^ {0,3}[-*][ \t]+([^:：]+)[:：](.*)$")
_KEYS = {
    "id": "id", "kind": "kind", "类型": "kind", "approval": "approval", "审批": "approval",
    "cooldown_hours": "cooldown_hours", "cooldown": "cooldown_hours", "冷却": "cooldown_hours",
    "冷却小时": "cooldown_hours", "required_pools": "required_pools", "pools": "required_pools",
    "额度池": "required_pools", "preferred_providers": "preferred_providers",
    "providers": "preferred_providers", "偏好池": "preferred_providers", "pool_strategy": "pool_strategy",
    "strategy": "pool_strategy", "池策略": "pool_strategy", "enabled": "enabled", "启用": "enabled",
    "repo_path": "repo_path", "branch_base": "branch_base", "execution_mode": "execution_mode",
}
_POOL_FIELDS = ("required_pools", "preferred_providers")
_EXECUTION_FIELDS = ("repo_path", "branch_base", "execution_mode")
_BOOL = {"true": True, "yes": True, "是": True, "1": True,
         "false": False, "no": False, "否": False, "0": False}
T = TypeVar("T")


class IdleTasksFileError(ValueError):
    def __init__(self, message: str, *, warnings: list[dict] | None = None):
        super().__init__(message)
        self.warnings = list(warnings or [])


@dataclass(frozen=True)
class ParsedIdleTasks:
    preamble: str
    tasks: list[IdleTaskSpec]
    warnings: list[dict]


def generate_task_id(title: str, existing_ids: set[str] | None = None) -> str:
    title = title.strip()
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", title).strip("-").lower() or "md"
    digest = sha1(title.encode("utf-8")).hexdigest()[:8]
    base = f"{slug[:60].rstrip('-')}_{digest}"
    candidate = base
    if existing_ids:
        suffix = 2
        while candidate in existing_ids:
            ending = f"_{suffix}"
            candidate = base[:80 - len(ending)] + ending
            suffix += 1
    return candidate


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] in "`\"'" and value[-1] == value[0]:
        return value[1:-1].strip()
    return value


def _split_pools(value: str) -> list[str]:
    value = value.strip()
    if value and value[0] not in value[1:-1]:
        value = _unquote(value)
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    return [item for part in re.split("[,，]", value) if (item := _unquote(part))]


def _headings(lines: list[str]):
    fence = ""
    for index, line in enumerate(lines):
        match = _FENCE.match(line)
        if fence:
            if match:
                marker, tail = match.groups()
                if marker.startswith(fence) and not tail.strip():
                    fence = ""
            continue
        if match:
            marker, tail = match.groups()
            if marker[0] == "~" or "`" not in tail:
                fence = marker
                continue
        heading = _HEADING.match(line)
        if heading:
            yield index, heading[1].strip()


def _parse_section(heading: str, lines: list[str]) -> tuple[IdleTaskSpec, bool]:
    checkbox = _CHECKBOX.match(heading)
    title = heading[checkbox.end():].strip() if checkbox else heading
    if not title:
        raise ValueError("任务标题为空")

    start = next((i for i, line in enumerate(lines) if line.strip()), len(lines))
    metadata = {}
    for line in lines[start:]:
        match = _METADATA.match(line)
        key = _KEYS.get(match[1].strip().casefold()) if match else None
        if key is None:
            break
        metadata[key] = _split_pools(match[2]) if key in _POOL_FIELDS else _unquote(match[2])
        start += 1
    prompt = "\n".join(lines[start:]).strip()
    if not prompt:
        raise ValueError("任务提示词为空")

    task_id = metadata["id"] if "id" in metadata else generate_task_id(title)
    if not re.fullmatch(ID_PATTERN, task_id):
        raise ValueError("id 格式不合法")
    kind = metadata.get("kind", "research")
    cooldown = re.fullmatch(r"([0-9]+)([hdw]?)", metadata.get("cooldown_hours", "72").lower())
    if not cooldown:
        raise ValueError("cooldown_hours 必须是正整数或带 h、d、w 后缀的时长")
    hours = int(cooldown[1]) * {"": 1, "h": 1, "d": 24, "w": 168}[cooldown[2]]
    enabled = True
    if checkbox:
        enabled = checkbox[1] != " "
    elif "enabled" in metadata:
        value = metadata["enabled"].casefold()
        if value not in _BOOL:
            raise ValueError("enabled 必须是布尔值")
        enabled = _BOOL[value]
    return IdleTaskSpec(
        id=task_id, title=title, prompt=prompt, enabled=enabled, kind=kind,
        approval=metadata.get("approval", "propose" if kind == "prototype" else "auto"),
        cooldown_hours=hours, pool_strategy=metadata.get("pool_strategy", "any"),
        required_pools=metadata.get("required_pools", []), preferred_providers=metadata.get("preferred_providers", []),
        **{field: metadata[field] for field in _EXECUTION_FIELDS if field in metadata},
    ), "id" in metadata


def parse_idle_tasks_markdown(text: str) -> ParsedIdleTasks:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    headings = list(_headings(lines))
    if not headings:
        return ParsedIdleTasks(text, [], [])

    preamble = "".join(line + "\n" for line in lines[:headings[0][0]])
    warnings = []
    sections = []
    for index, (line, heading) in enumerate(headings):
        end = headings[index + 1][0] if index + 1 < len(headings) else len(lines)
        location = {"heading": heading, "line": line + 1}
        try:
            task, explicit = _parse_section(heading, lines[line + 1:end])
        except ValidationError as exc:
            reason = "; ".join(f"{error['loc'][0]}: {error['msg']}" for error in exc.errors(include_input=False))
            warnings.append({**location, "reason": reason})
        except ValueError as exc:
            warnings.append({**location, "reason": str(exc)})
        else:
            sections.append((task, explicit, location))

    occupied = {task.id for task, explicit, _ in sections if explicit}
    seen: set[str] = set()
    tasks = []
    for task, explicit, location in sections:
        if explicit and task.id in seen:
            warnings.append({**location, "reason": "id 重复"})
            continue
        if not explicit and task.id in occupied:
            task = task.model_copy(update={"id": generate_task_id(task.title, occupied)})
        occupied.add(task.id)
        seen.add(task.id)
        tasks.append(task)
    return ParsedIdleTasks(preamble, tasks, sorted(warnings, key=lambda warning: warning["line"]))


def render_idle_tasks_markdown(tasks: list[IdleTaskSpec], *, preamble: str | None = None) -> str:
    intro = preamble if preamble and preamble.strip() else DEFAULT_PREAMBLE
    if not tasks:
        return intro
    if not intro.endswith("\n"):
        intro += "\n"

    sections = []
    for task in tasks:
        checked = "x" if task.enabled else " "
        lines = [
            f"## [{checked}] {task.title}", f"- id: {task.id}", f"- kind: {task.kind}",
            f"- approval: {task.approval}", f"- cooldown_hours: {task.cooldown_hours}",
        ]
        for field in _POOL_FIELDS:
            if values := getattr(task, field):
                lines.append(f"- {field}: {', '.join(values)}")
        if task.pool_strategy != "any":
            lines.append(f"- pool_strategy: {task.pool_strategy}")
        for field in _EXECUTION_FIELDS:
            if (value := getattr(task, field)) is not None:
                lines.append(f"- {field}: {value}")
        lines.extend(("", task.prompt.strip()))
        sections.append("\n".join(lines))
    return intro + "\n\n".join(sections) + "\n"


def load_idle_tasks_file(path: str | Path) -> ParsedIdleTasks:
    try:
        text = Path(path).expanduser().read_text(encoding="utf-8")
    except FileNotFoundError:
        return ParsedIdleTasks(DEFAULT_PREAMBLE, [], [])
    return parse_idle_tasks_markdown(text)


def mutate_idle_tasks_file(
    path: str | Path, mutator: Callable[[list[IdleTaskSpec]], tuple[list[IdleTaskSpec], T]],
) -> tuple[list[IdleTaskSpec], T]:
    """Apply a mutation returning (new_tasks, result) under the document's exclusive lock."""
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".lock")
    with open(lock, "ab", opener=lambda name, flags: os.open(name, flags, 0o600)) as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        parsed = load_idle_tasks_file(path)
        if parsed.warnings:
            raise IdleTasksFileError("闲时任务文档存在格式告警，拒绝覆盖", warnings=parsed.warnings)
        # Copy the models so an in-place edit by the mutator cannot change the baseline.
        tasks, result = mutator([task.model_copy(deep=True) for task in parsed.tasks])
        try:
            if any(not isinstance(task, IdleTaskSpec) for task in tasks):
                raise IdleTasksFileError("闲时任务必须是 IdleTaskSpec")
            tasks = [IdleTaskSpec.model_validate(task.model_dump()) for task in tasks]
        except ValidationError as exc:
            raise IdleTasksFileError("闲时任务字段不合法") from exc
        if any(not re.fullmatch(ID_PATTERN, task.id) for task in tasks):
            raise IdleTasksFileError("闲时任务 id 格式不合法")
        if len({task.id for task in tasks}) != len(tasks):
            raise IdleTasksFileError("闲时任务 id 重复")
        if tasks == parsed.tasks:
            return tasks, result

        markdown = render_idle_tasks_markdown(tasks, preamble=parsed.preamble)
        rendered = parse_idle_tasks_markdown(markdown)
        if rendered.warnings or rendered.tasks != tasks:
            raise IdleTasksFileError("闲时任务无法无损写入 Markdown", warnings=rendered.warnings)
        try:
            mode = path.stat().st_mode & 0o777
        except FileNotFoundError:
            mode = 0o600
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
                temporary = Path(output.name)
                output.write(markdown)
                output.flush()
                os.fsync(output.fileno())
            os.chmod(temporary, mode)
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return tasks, result
