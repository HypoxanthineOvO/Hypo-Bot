"""Audit the local L2 skill store and optionally archive eligible skills."""

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from itertools import combinations
import json
import os
from pathlib import Path
import re
import stat
import sys
from unicodedata import normalize
from uuid import uuid4

import yaml

_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_CURRENT = re.compile(r"versions/([A-Za-z0-9][A-Za-z0-9._-]{0,63})")
_HEADER_LIMIT = 64 * 1024
_YAML_TAG = "tag:yaml.org,2002:"


@dataclass(frozen=True)
class SkillIssue:
    name: str
    reason: str


@dataclass(frozen=True)
class DuplicateSkill:
    first: str
    second: str
    similarity: float


@dataclass(frozen=True)
class SkillTidyReport:
    audited_at: datetime
    stale_days: int
    stale: tuple[SkillIssue, ...]
    duplicates: tuple[DuplicateSkill, ...]
    damaged: tuple[SkillIssue, ...]


@dataclass(frozen=True)
class _Skill:
    name: str
    title: str
    description: str
    last_activity: datetime


class _FrontmatterLoader(yaml.SafeLoader):
    # Pi Host uses YAML 1.2, where e.g. "on" and ISO dates are strings.
    yaml_implicit_resolvers = {
        key: [(tag, pattern) for tag, pattern in resolvers
              if tag.removeprefix(_YAML_TAG) not in {"bool", "int", "float", "timestamp", "merge"}]
        for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise yaml.YAMLError("YAML aliases are unsupported")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        result = {}
        for key, value in self.construct_pairs(node, deep=deep):
            if not isinstance(key, str) or key in result:
                raise yaml.YAMLError("Invalid or duplicate YAML key")
            result[key] = value
        return result


_FrontmatterLoader.add_implicit_resolver(
    _YAML_TAG + "bool", re.compile(r"^(?:[Tt]rue|TRUE|[Ff]alse|FALSE)$"), "tTfF",
)
_FrontmatterLoader.add_implicit_resolver(
    _YAML_TAG + "int", re.compile(r"^(?:[-+]?[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+)$"), "+-0123456789",
)
_FrontmatterLoader.add_constructor(
    _YAML_TAG + "int", lambda loader, node: int(node.value, 0 if node.value.startswith(("0o", "0x")) else 10),
)
_FrontmatterLoader.add_implicit_resolver(
    _YAML_TAG + "float",
    re.compile(r"^(?:[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?|"
               r"[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$"),
    "+-.0123456789",
)


def _root(dynamic_dir: str | Path) -> Path:
    if not os.fspath(dynamic_dir):
        raise ValueError("动态 Skill 目录不能为空")
    root = Path(os.path.abspath(Path(dynamic_dir).expanduser()))
    skills = Path(os.environ.get("HYPO_PI_SKILLS_DIR") or "~/.agents/skills").expanduser().resolve()
    data = _data_dir().resolve()
    dynamic = Path(_default_dynamic_dir()).expanduser().absolute()
    if (
        root.is_relative_to(skills) or skills.is_relative_to(root)
        or data.is_relative_to(root)
        or (root.is_relative_to(data) and root != dynamic)
        or (".agents", "skills") in zip(root.parts, root.parts[1:])
    ):
        raise ValueError("动态 Skill 目录与受保护目录重叠")
    existing = Path(root.anchor)
    for part in root.parts[1:]:
        existing /= part
        try:
            _require_dir(existing)
        except FileNotFoundError:
            break
        except ValueError:
            raise ValueError("动态 Skill 目录不能使用符号链接或非目录") from None
    return root


def _utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _stamp(value: datetime) -> str:
    return _utc(value).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _require_dir(path: Path) -> None:
    if not stat.S_ISDIR(path.lstat().st_mode):
        raise ValueError("版本路径不是实际目录")


@contextmanager
def _regular_file(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Skill 文件不是独立的普通文件")
        yield stream


def _frontmatter(path: Path) -> dict:
    with _regular_file(path) as stream:
        remaining = _HEADER_LIMIT
        opening = stream.readline(remaining + 1)
        if not re.fullmatch(rb"(?:\xef\xbb\xbf)?---[ \t]*\r?\n", opening):
            raise ValueError("缺少 YAML frontmatter")
        remaining -= len(opening)
        lines = []
        while remaining > 0:
            line = stream.readline(remaining + 1)
            if not line or len(line) > remaining:
                break
            if re.fullmatch(rb"---[ \t]*(?:\r?\n)?", line):
                data = yaml.load(b"".join(lines).decode("utf-8"), Loader=_FrontmatterLoader)
                if isinstance(data, dict):
                    return data
                raise ValueError("YAML frontmatter 不是映射")
            remaining -= len(line)
            lines.append(line)
    raise ValueError("缺少完整的 YAML frontmatter")


def _activity_at(skill: Path) -> datetime:
    try:
        with _regular_file(skill / "meta.json") as stream:
            meta = json.load(stream)
        if isinstance(meta, dict):
            dates = []
            for field in ("last_used_at", "updated_at"):
                if isinstance(meta.get(field), str):
                    try:
                        dates.append(_utc(datetime.fromisoformat(meta[field])))
                    except ValueError:
                        continue
            if dates:
                return max(dates)
    except (OSError, ValueError):
        pass
    return datetime.fromtimestamp(skill.lstat().st_mtime, timezone.utc)


def _inspect(skill: Path) -> _Skill | SkillIssue:
    name = skill.name
    try:
        _require_dir(skill)
        target = _CURRENT.fullmatch(os.readlink(skill / "current"))
        if not target:
            raise ValueError("current 指针越出版本目录或格式无效")
        versions = skill / "versions"
        version = versions / target[1]
        _require_dir(versions)
        _require_dir(version)
        if version.resolve(strict=True) != version:
            raise ValueError("current 指针越出版本目录")
        fields = _frontmatter(version / "SKILL.md")
        description = fields.get("description")
        if fields.get("name") != name or not isinstance(description, str) or not description.strip():
            raise ValueError("SKILL.md 的 name 或 description 无效")
        title = fields.get("title")
        return _Skill(name, title if isinstance(title, str) and title.strip() else name,
                      description, _activity_at(skill))
    except FileNotFoundError:
        return SkillIssue(name, "current 断链或缺少 SKILL.md")
    except OSError:
        return SkillIssue(name, "current 不是符号链接或文件不可读")
    except (ValueError, yaml.YAMLError):
        return SkillIssue(name, "current 路径或 YAML frontmatter 无效")


def _text(value: str) -> str:
    return "".join(char for char in normalize("NFKC", value).casefold() if char.isalnum())


def _similarity(left: str, right: str) -> float:
    if left and left == right:
        return 1.0
    if min(len(left), len(right)) < 8:
        return 0.0
    return SequenceMatcher(None, left, right, autojunk=False).ratio()


def _stale_issue(skill: _Skill, cutoff: datetime) -> SkillIssue | None:
    if skill.last_activity < cutoff:
        return SkillIssue(skill.name, f"最近活动于 {_stamp(skill.last_activity)}")
    return None


def audit_dynamic_skills(dynamic_dir: str | Path, *, stale_days: int = 30,
                         now: datetime | None = None) -> SkillTidyReport:
    """Read the active tree and identify stale, similar and damaged skills."""
    if stale_days < 0:
        raise ValueError("stale_days 不能小于 0")
    root = _root(dynamic_dir)
    now = _utc(now or datetime.now(timezone.utc))
    cutoff = now - timedelta(days=stale_days)
    stale, damaged, duplicates, signatures = [], [], [], []
    for path in sorted(root.iterdir()) if root.exists() else ():
        if not _NAME.fullmatch(path.name):
            continue
        try:
            entry = path.lstat()
        except FileNotFoundError:
            continue
        if not (stat.S_ISDIR(entry.st_mode) or stat.S_ISLNK(entry.st_mode)):
            continue
        skill = _inspect(path)
        if isinstance(skill, SkillIssue):
            damaged.append(skill)
            continue
        if issue := _stale_issue(skill, cutoff):
            stale.append(issue)
        signatures.append((skill.name, _text(skill.title)[:1024], _text(skill.description)[:1024]))
    for (left, title_left, desc_left), (right, title_right, desc_right) in combinations(signatures, 2):
        similarity = max(_similarity(title_left, title_right), _similarity(desc_left, desc_right))
        if similarity >= 0.85:
            duplicates.append(DuplicateSkill(left, right, round(similarity, 3)))
    return SkillTidyReport(now, stale_days, tuple(stale), tuple(duplicates), tuple(damaged))


@contextmanager
def _skill_lock(root: Path, name: str):
    # Pi Host uses the same per-skill directory lock around writes.
    locks = root / ".locks"
    locks.mkdir(mode=0o700, exist_ok=True)
    _require_dir(locks)
    lock = locks / name
    lock.mkdir(mode=0o700)
    try:
        yield
    finally:
        lock.rmdir()


def _archive(root: Path, skill: Path, reason: str) -> str:
    archives = root / "_archived"
    archives.mkdir(mode=0o700, exist_ok=True)
    _require_dir(archives)
    archived_at = _stamp(datetime.now(timezone.utc))
    archive_name = archived_at.replace(":", "-").replace(".", "-") + f"-{uuid4().hex[:8]}-{skill.name}"
    target = archives / archive_name
    if os.path.lexists(target):
        raise FileExistsError("归档目标已存在")
    record = dict(name=skill.name, archive_name=archive_name, reason=reason, archived_at=archived_at)
    manifest = skill / ".archive.json"
    temporary = skill / f".metadata-{uuid4().hex}"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(record, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        temporary.replace(manifest)
    finally:
        temporary.unlink(missing_ok=True)
    skill.rename(target)
    return archive_name


def apply_tidy_plan(dynamic_dir: str | Path, plan: SkillTidyReport, *, dry_run: bool = True) -> str:
    """Render a weekly Markdown report and, when requested, archive eligible skills."""
    root = _root(dynamic_dir)
    cutoff = plan.audited_at - timedelta(days=plan.stale_days)
    lines = ["# 动态 Skill 周报", "", f"检查时间 {_stamp(plan.audited_at)}", ""]
    for title, issues in (("过期 Skill", plan.stale), ("损坏 Skill", plan.damaged)):
        lines.extend([f"## {title}", ""])
        for issue in issues:
            if not _NAME.fullmatch(issue.name):
                raise ValueError("归档计划包含无效的 Skill 名称")
            lines.append(f"- `{issue.name}`。{issue.reason}")
            if dry_run:
                lines.append("  建议归档。")
                continue
            skill = root / issue.name
            try:
                with _skill_lock(root, issue.name):
                    _require_dir(skill)
                    current = _inspect(skill)
                    eligible = isinstance(current, SkillIssue) if title == "损坏 Skill" else (
                        isinstance(current, _Skill) and _stale_issue(current, cutoff) is not None
                    )
                    if not eligible:
                        lines.append("  状态已变化，跳过归档。")
                        continue
                    archive_name = _archive(root, skill, f"{title}。{issue.reason}")
                lines.append(f"  已归档至 `_archived/{archive_name}`，恢复清单位于其中的 `.archive.json`。")
            except (OSError, ValueError) as error:
                lines.append(f"  跳过归档（{type(error).__name__}）。")
        lines.append("")
    lines.extend(["## 疑似重复 Skill", ""])
    for pair in plan.duplicates:
        lines.append(f"- `{pair.first}` 与 `{pair.second}`（相似度 {pair.similarity:.0%}），建议人工核对。")
    return "\n".join(lines) + "\n"


def _data_dir() -> Path:
    return Path(os.environ.get("HYPO_AGENT_DATA_DIR") or "~/.local/share/hypo-agent").expanduser()


def _default_dynamic_dir() -> str:
    return os.environ.get("HYPO_PI_DYNAMIC_SKILLS_DIR") or str(_data_dir() / "dynamic-skills")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="审计或归档 L2 动态 Skill 目录")
    parser.add_argument("--dynamic-dir", default=_default_dynamic_dir(), help="动态 Skill 目录路径")
    parser.add_argument("--stale-days", type=int, default=30, help="判定未使用的天数阈值（默认 30）")
    parser.add_argument("--apply", action="store_true", help="执行可逆归档（默认为 dry-run 只出报告）")
    args = parser.parse_args(argv)
    try:
        report = audit_dynamic_skills(args.dynamic_dir, stale_days=args.stale_days)
        output = apply_tidy_plan(args.dynamic_dir, report, dry_run=not args.apply)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    sys.stdout.write(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
