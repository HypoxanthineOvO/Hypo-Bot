"""Attribute disk usage to a bounded set of directories or an optional host snapshot."""

from datetime import datetime, timezone
import getpass
import json
import os
from pathlib import Path
import subprocess
import time

from .users import UserDirectory

GIB = 2**30
USER_MOUNTS = {"/home": "/home", "/scratch": "/scratch/users", "/cold": "/cold/user"}
# Order lighter /var subtrees before multi-million-file /opt and /usr so fast targets always finish.
VAR_TARGETS = ("/var/cache", "/var/log", "/var/lib")
# How to free space in a system directory, keyed by path prefix. Used with the measured size of that path.
SYSTEM_PATH_HINTS = (
    ("/var/log", "用 journalctl --vacuum-size 收缩日志并检查是否有异常刷屏的服务"),
    ("/var/cache", "清理包管理器缓存（如 apt clean）"),
    ("/var/lib/docker", "用 docker system df 查看后清理不用的镜像和容器"),
    ("/var/lib", "查看其中 docker、containerd 或数据库目录的占用"),
    ("/tmp", "清理过期的临时文件"),
    ("/opt", "卸载不再使用的软件"),
    ("/root", "清理 root 目录下的大文件"),
    ("/usr", "卸载不再需要的软件包"),
)
DEFAULT_SNAPSHOT_PATH = "/var/lib/btrfs-space-status/disk-consumers.json"
SNAPSHOT_MAX_AGE_S = 6 * 3600
PARTIAL_OWNER_MAJOR_MIN_BYTES = 256 * GIB


def _local_directory(path, device):
    try:
        return not path.is_symlink() and path.is_dir() and path.stat().st_dev == device
    except OSError:
        return False


def _can_scan(path):
    try:
        return os.access(path, os.R_OK | os.X_OK)
    except OSError:
        return False


def _user_targets(root, base, device):
    if not _local_directory(base, device):
        base = root
    try:
        paths = list(base.iterdir())
        if not paths and base != root:
            paths = [path for path in root.iterdir() if path != base]
    except OSError:
        return []
    return sorted(path for path in paths if _local_directory(path, device))


def _targets(mount):
    root = Path(mount)
    if root.is_symlink():
        return []
    device = root.stat().st_dev
    if mount in USER_MOUNTS:
        return _user_targets(root, Path(USER_MOUNTS[mount]), device)
    if mount == "/tmp":
        return [root] if _local_directory(root, device) else []

    var = Path("/var")
    targets = []
    if _local_directory(var, device):
        targets = [path for name in VAR_TARGETS if _local_directory(path := Path(name), device)] or [var]
    if mount == "/":
        targets.extend(path for name in ("/opt", "/tmp", "/root", "/usr")
                       if _local_directory(path := Path(name), device))
    elif mount == "/opt":
        try:
            targets = sorted(path for path in root.iterdir() if _local_directory(path, device))
        except OSError:
            return []
    return targets


def _fmt_size(gib):
    return f"{gib / 1024:.1f} TiB" if gib >= 1024 else f"{gib:.0f} GiB"


def _system_suggestion(top):
    rows = [row for row in top if row["bytes"] >= GIB]
    if not rows:
        return ""
    steps = []
    for row in rows:
        hint = next((text for prefix, text in SYSTEM_PATH_HINTS
                     if row["path"] == prefix or row["path"].startswith(prefix + "/")), "确认其中哪些文件可以删除")
        steps.append(f"{row['path']}（{_fmt_size(row['gib'])}）：{hint}")
    return "按占用从高到低处理：" + "；".join(steps) + "。"


def _suggestion(top, owner_is_major, user_mount, *, partial=False):
    if not user_mount:
        return _system_suggestion(top)
    peers = [f"{row['name']}（{_fmt_size(row['gib'])}）" for row in top if not row["is_owner"] and row["bytes"] >= GIB]
    peers_text = "、".join(peers)
    if owner_is_major and peers:
        return f"你本人目录占比较高，请先清理大文件；也可通知高占用成员清理：{peers_text}"
    if owner_is_major:
        own = next((row for row in top if row["is_owner"]), None)
        return (f"你本人目录 {own['path']} 占用 {_fmt_size(own['gib'])}，是最大头，先清理其中的大文件或缓存。"
                if own else "你本人目录占用最高，先清理其中的大文件或缓存。")
    if peers:
        return f"建议通知占用最高的成员及时清理：{peers_text}"
    if partial:
        return "受目录权限限制无法直接统计其他成员，如需按成员定位建议启用宿主机只读统计快照。"
    return ""


def _parse_iso_ts(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _read_snapshot(mount: str, snapshot_path, *, now: datetime | None = None) -> dict[str, int] | None:
    target = Path(snapshot_path or os.environ.get("HYPO_DISK_CONSUMERS_FILE") or DEFAULT_SNAPSHOT_PATH).expanduser()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    generated = _parse_iso_ts(data.get("generated_at"))
    if generated is None:
        return None
    ref_now = now or datetime.now(timezone.utc)
    if (ref_now - generated).total_seconds() > SNAPSHOT_MAX_AGE_S:
        return None
    mounts = data.get("mounts")
    if not isinstance(mounts, dict) or mount not in mounts:
        return None
    entries = mounts[mount]
    if not isinstance(entries, list):
        return None
    sizes = {}
    for row in entries:
        if not isinstance(row, dict):
            return None
        path = row.get("path")
        raw_bytes = row.get("bytes")
        if isinstance(path, str) and path and type(raw_bytes) is int and raw_bytes >= 0:
            sizes[path] = raw_bytes
    return sizes


def _build_report(mount: str, sizes: dict[str, int], *, users, owner_usernames, top_n: int,
                  used_bytes: int | None, unreadable_count: int, timed_out_count: int,
                  source: str, error: str | None = None) -> dict:
    user_mount = mount in USER_MOUNTS
    partial = unreadable_count > 0 or timed_out_count > 0
    if owner_usernames is None:
        owner_usernames = (os.environ.get("HYPO_OWNER_USERNAMES") or getpass.getuser()).split(",")
    owners = {name.strip() for name in owner_usernames if name.strip()}
    if user_mount:
        users = users or UserDirectory.load()

    scanned = sum(sizes.values())
    total = used_bytes if (used_bytes is not None and used_bytes > 0) else scanned
    top = []
    for path, size in sorted(sizes.items(), key=lambda item: (-item[1], item[0]))[:max(0, top_n)]:
        username = Path(path).name if user_mount else None
        name = users.resolve_user(username) if user_mount else path
        if user_mount and name == "未知用户":
            name = username
        top.append(dict(
            path=path,
            username=username,
            name=name,
            bytes=size,
            gib=round(size / GIB, 1),
            share_pct=round(size * 100 / total, 1) if total else 0.0,
            is_owner=username in owners,
        ))

    if partial:
        owner_is_major = any(
            row["is_owner"] and (
                (used_bytes is not None and used_bytes > 0 and row["bytes"] * 4 >= used_bytes)
                or (used_bytes is None and row["bytes"] >= PARTIAL_OWNER_MAJOR_MIN_BYTES)
            )
            for row in top
        )
    else:
        owner_is_major = any(
            row["is_owner"] and row["bytes"] > 0 and (index == 0 or (scanned > 0 and row["bytes"] * 4 >= scanned))
            for index, row in enumerate(top)
        )

    displayed = [row for row in top if row["bytes"] >= GIB]
    entries = [f"{row['name']}{'（本人）' if row['is_owner'] else ' '}{_fmt_size(row['gib'])}"
               for row in displayed]
    if entries:
        prefix = "可见主要占用：" if partial else "主要占用："
        summary_line = prefix + "、".join(entries)
        if partial and unreadable_count > 0:
            summary_line += f"（另有 {unreadable_count} 个目录无权查看）"
    elif partial:
        notes = []
        if unreadable_count:
            notes.append(f"{unreadable_count} 个{'成员' if user_mount else ''}目录权限受限")
        if timed_out_count:
            notes.append(f"{timed_out_count} 个目录扫描超时")
        summary_line = "受权限或耗时限制（" + "、".join(notes) + "），未能完成全盘归因。"
    else:
        summary_line = ""

    report = dict(
        mount=mount,
        total_bytes=scanned,
        top=top,
        owner_is_major=owner_is_major,
        partial=partial,
        unreadable_count=unreadable_count,
        timed_out_count=timed_out_count,
        source=source,
        summary_line=summary_line,
        suggestion=_suggestion(top, owner_is_major, user_mount, partial=partial),
    )
    if error:
        report["error"] = error
    return report


def inspect_mount_consumers(mount: str, *, users=None, owner_usernames=None, timeout_s: float = 8.0,
                            top_n: int = 5, runner=None, used_bytes: int | None = None,
                            snapshot_path: str | Path | None = None, now: datetime | None = None) -> dict:
    user_mount = mount in USER_MOUNTS
    base_result = dict(
        mount=mount, total_bytes=0, top=[], owner_is_major=False, partial=False,
        unreadable_count=0, timed_out_count=0, source="du", summary_line="",
        suggestion="",
    )
    if not user_mount and mount not in {"/", "/var", "/tmp", "/opt"}:
        return dict(base_result, error="unsupported_mount", suggestion="")

    if snapshot_path is not None or runner is None:
        snapshot_sizes = _read_snapshot(mount, snapshot_path, now=now)
        if snapshot_sizes is not None:
            return _build_report(
                mount, snapshot_sizes, users=users, owner_usernames=owner_usernames,
                top_n=top_n, used_bytes=used_bytes, unreadable_count=0,
                timed_out_count=0, source="snapshot",
            )

    try:
        targets = _targets(mount)
    except OSError:
        return dict(base_result, error="unavailable")
    if not targets:
        return base_result

    readable = [path for path in targets if _can_scan(path)]
    unreadable_count = len(targets) - len(readable)
    if not readable:
        return _build_report(
            mount, {}, users=users, owner_usernames=owner_usernames, top_n=top_n,
            used_bytes=used_bytes, unreadable_count=unreadable_count, timed_out_count=0,
            source="du",
        )

    sizes: dict[str, int] = {}
    timed_out_count = 0
    failed_count = 0
    deadline = time.monotonic() + max(0.05, timeout_s)
    exec_runner = runner or subprocess.run
    for idx, path in enumerate(readable):
        remaining = deadline - time.monotonic()
        if remaining <= 0.02:
            timed_out_count += len(readable) - idx
            break
        left = len(readable) - idx
        per_target_timeout = max(0.05, min(remaining, remaining * 1.5 / left))
        target_str = str(path)
        try:
            output = exec_runner(
                ["/usr/bin/du", "-s", "-B1", "-x", "--", target_str],
                capture_output=True, encoding="utf-8", errors="replace",
                timeout=per_target_timeout, check=False,
            )
        except subprocess.TimeoutExpired:
            timed_out_count += 1
            continue
        except (OSError, subprocess.SubprocessError):
            failed_count += 1
            continue

        matched = False
        for line in output.stdout.split("\n"):
            raw_size, _, out_path = line.partition("\t")
            if out_path == target_str and raw_size.isascii() and raw_size.isdigit():
                sizes[target_str] = int(raw_size)
                matched = True
        if not matched and output.returncode:
            failed_count += 1

    error = None
    if not sizes:
        if timed_out_count and timed_out_count == len(readable):
            error = "timeout"
        elif failed_count and failed_count == len(readable):
            error = "unavailable"
    return _build_report(
        mount, sizes, users=users, owner_usernames=owner_usernames, top_n=top_n,
        used_bytes=used_bytes, unreadable_count=unreadable_count,
        timed_out_count=timed_out_count, source="du", error=error,
    )
