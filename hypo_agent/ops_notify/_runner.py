"""State and delivery utilities shared by the operations runners."""

import asyncio
from contextlib import contextmanager
import fcntl
import hashlib
from importlib import import_module
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
from zoneinfo import ZoneInfo

from hypo_agent.schema import AgentError
from .deliver import DeliveryResult

log = logging.getLogger(__name__)
TZ = ZoneInfo("Asia/Shanghai")
DATA_DIR = Path(os.environ.get("HYPO_AGENT_DATA_DIR") or "~/.local/share/hypo-agent")


def hermes_home():
    return Path(os.environ.get("HERMES_HOME") or "~/.hermes").expanduser()


def read_json(path):
    with Path(path).expanduser().open(encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        raise ValueError("状态必须是 JSON 对象")
    return value


def read_legacy(path):
    try:
        return read_json(path)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        log.warning("无法读取旧巡检状态")
        return {}


def save_state(path, state):
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            json.dump(state, handle, ensure_ascii=False, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


@contextmanager
def locked_state(path, *, dry_run=False):
    """Lock a stable sidecar so replacement of the state never drops the lock."""
    path = Path(path).expanduser()

    def load():
        try:
            return read_json(path), False
        except FileNotFoundError:
            return {}, True

    if dry_run:
        state, first = load()
        yield path, state, first
        return

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path.with_suffix(path.suffix + ".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.fchmod(fd, 0o600)
        state, first = load()
        yield path, state, first
        save_state(path, state)
    finally:
        os.close(fd)


def load_fleet():
    if directory := os.environ.get("HYPO_FLEET_SCRIPTS"):
        scripts = Path(directory).expanduser()
        if scripts.is_dir() and str(scripts) not in sys.path:
            sys.path.insert(0, str(scripts))
    try:
        return import_module("hermes_fleet_monitor")
    except ModuleNotFoundError as exc:
        log.warning("无法加载 Hermes 主机探测模块（缺失=%s，HYPO_FLEET_SCRIPTS=%s）",
                    exc.name, directory or "未设置")
        return None
    except ImportError as exc:
        log.warning("无法加载 Hermes 主机探测模块（原因=%s）", type(exc).__name__)
        return None


def version_key(key, facts):
    encoded = json.dumps(facts, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return f"{key}:{hashlib.sha256(encoded.encode()).hexdigest()[:24]}"


def notification(card, source, severity, topic, key, *, source_label=None):
    html, plain = card
    return dict(severity=severity, topic=topic, dedup_key=key, html_text=html, plain_text=plain,
                source=source, source_label=source_label or plain.splitlines()[-1].rsplit(" · ", 1)[0])


def deliver_message(notifier, message, *, dry_run=False, archive_only=False):
    if dry_run:
        print(message["plain_text"])
        return DeliveryResult(False, True, alerted=message["severity"] == "alert", tg_required=False)
    try:
        if archive_only:
            message = {**message, "archive_only": True}
        result = asyncio.run(notifier.deliver(**message))
    except (AgentError, OSError, ValueError):
        log.warning("系统通知投递失败")
        return DeliveryResult(False, False)
    if not archive_only and not result.telegram_done:
        log.warning("系统通知未收到 Telegram 投递回执")
    if not result.core_ok:
        log.warning("系统通知未收到 Core 归档回执")
    return result


def send(notifier, message, *, dry_run=False):
    result = deliver_message(notifier, message, dry_run=dry_run)
    return result.complete(message["severity"])
