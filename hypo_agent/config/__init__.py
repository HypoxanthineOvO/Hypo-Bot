"""配置整体切换，旧快照保留供在途批次使用。"""
import asyncio
import json
import os
from pathlib import Path
from watchfiles import awatch
from hypo_agent.brand import CONFIG_FILENAMES
from hypo_agent.egress import SEAL_PORT, assert_l2_egress_sealed
from hypo_agent.schema import JournalEntry, new_id, now
from hypo_agent.shared.secrets import redact_secrets
from .runtime import *
from .loader import load, FILES
from .capability_profile import CAPABILITY_PROFILE_ENV, check_capabilities
from .errors import ConfigLoadError

MAX_IN_MEMORY_SNAPSHOTS = 16
REDACTED_PLACEHOLDER = "[已隐藏密钥]"
_SECRET_KEYS = frozenset({
    "console_token",
    "token",
    "auth_token",
    "access_token",
    "refresh_token",
    "session_token",
    "api_key",
    "secret_key",
    "access_key",
    "client_secret",
    "secret",
    "password",
    "passwd",
    "pwd",
    "authorization",
    "cookie",
    "jwt",
})
_ENV_DICT_KEYS = frozenset({"env", "extra_env"})
_ENV_SECRET_MARKERS = ("token", "secret", "password", "passwd", "api_key", "apikey", "auth", "cookie", "credential")


def _is_env_secret_key(key: str) -> bool:
    lower = key.lower()
    return any(marker in lower for marker in _ENV_SECRET_MARKERS)


def redact_snapshot_data(value, *, _in_env: bool = False):
    """返回配置快照字典的脱敏副本，避免把明文凭据写进历史审计表。"""
    if isinstance(value, dict):
        sanitized = {}
        for key, item in value.items():
            key_text = str(key)
            key_lower = key_text.lower()
            if isinstance(item, str) and item and (
                key_lower in _SECRET_KEYS or (_in_env and _is_env_secret_key(key_text))
            ):
                sanitized[key] = REDACTED_PLACEHOLDER
            else:
                sanitized[key] = redact_snapshot_data(item, _in_env=key_lower in _ENV_DICT_KEYS)
        return sanitized
    if isinstance(value, list):
        return [redact_snapshot_data(item, _in_env=_in_env) for item in value]
    if isinstance(value, str):
        return redact_secrets(value, include_shareable_keys=True)
    return value


def _canonical_json(data) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _redacted_snapshot_json(snapshot: Snapshot) -> str:
    return _canonical_json(redact_snapshot_data(snapshot.model_dump(mode="json")))


def _latest_stored_redacted_json(raw_data: str | None) -> str | None:
    if not raw_data:
        return None
    try:
        parsed = json.loads(raw_data)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    return _canonical_json(redact_snapshot_data(parsed))


class ConfigManager:
    def __init__(self, directory, store):
        self._seal_port = os.environ.get(SEAL_PORT)
        self._capability_profile = os.environ.get(CAPABILITY_PROFILE_ENV)
        self.directory, self.store = Path(directory).expanduser().resolve(), store
        row = store.db.execute(
            "SELECT version, data FROM config_versions ORDER BY version DESC LIMIT 1"
        ).fetchone()
        self.version = row[0] if row else 0
        self._latest_stored_canonical = _latest_stored_redacted_json(row[1]) if row else None
        self.snapshots = {}
        self.current = None
        self._validation_failed = False
        self.reload(initial=True)

    def _remember_snapshot(self, version, snapshot):
        self.snapshots.pop(version, None)
        self.snapshots[version] = snapshot
        while len(self.snapshots) > MAX_IN_MEMORY_SNAPSHOTS:
            oldest = next(iter(self.snapshots))
            del self.snapshots[oldest]

    def _check_egress(self, snapshot):
        if self._seal_port is None:
            return
        try:
            port = int(self._seal_port)
        except ValueError:
            port = 0
        assert_l2_egress_sealed(snapshot, port, self.directory.parent)

    def load(self):
        snapshot = load(self.directory)
        self._check_egress(snapshot)
        if self._capability_profile is not None:
            problems = check_capabilities(snapshot, profile=self._capability_profile)
            if problems:
                raise ConfigLoadError("能力登记不符合启动档位", "；".join(problems))
        return snapshot

    def reload(self, initial=False):
        try:
            candidate = self.load()
        except Exception as exc:
            self._validation_failed = True
            summary = getattr(exc, "summary", "配置没有换上，继续用旧的：配置校验失败")
            self.record("error", summary, {"error": str(exc)}, "failed")
            if initial:
                raise
            return False
        if self.current is None:
            candidate_json = _redacted_snapshot_json(candidate)
            if self._latest_stored_canonical is not None and candidate_json == self._latest_stored_canonical:
                self.current = candidate
                self._latest_stored_canonical = None
                self._remember_snapshot(self.version, candidate)
                self._validation_failed = False
                return True
        elif candidate == self.current:
            if self._validation_failed:
                self.record("config_change", f"配置已恢复可用，仍是第 {self.version} 版",
                            {"version": self.version, "recovered": True})
            self._validation_failed = False
            return True
        else:
            candidate_json = _redacted_snapshot_json(candidate)
        version = self.version + 1
        with self.store.transaction():
            self.store.db.execute("INSERT INTO config_versions VALUES(?,?)",
                                  (version, candidate_json))
            self.record("config_change", f"配置已换为第 {version} 版", {"version": version}, version=version)
        self.current, self.version = candidate, version
        self._latest_stored_canonical = None
        self._remember_snapshot(version, candidate)
        self._validation_failed = False
        return True

    def record(self, action, summary, detail, outcome="ok", version=None):
        self.store.journal.put(JournalEntry(id=new_id("jr"), at=now(self.current.runtime.timezone if self.current else None), trace_id="system",
            module="core", action=action, summary=summary, detail=detail,
            outcome=outcome, config_version=version or self.version))

    def at(self, version):
        snapshot = self.snapshots.get(version)
        return snapshot if snapshot is not None else self.current

    async def watch(self):
        filenames = {*CONFIG_FILENAMES, *(f"{n}.yaml" for n in FILES)}
        async for changes in awatch(self.directory, debounce=150, step=50, recursive=False):
            if any(Path(path).name in filenames for _, path in changes):
                self.reload()


def build(directory, store):
    return ConfigManager(directory, store)
