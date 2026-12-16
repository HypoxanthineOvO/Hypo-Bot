"""配置整体切换，旧快照保留供在途批次使用。"""
import asyncio
import json
import os
from pathlib import Path
from watchfiles import awatch
from hypo_agent.brand import CONFIG_FILENAMES
from hypo_agent.egress import SEAL_PORT, assert_l2_egress_sealed
from hypo_agent.schema import JournalEntry, new_id, now
from .runtime import *
from .loader import load, FILES
from .capability_profile import CAPABILITY_PROFILE_ENV, check_capabilities
from .errors import ConfigLoadError


class ConfigManager:
    def __init__(self, directory, store):
        self._seal_port = os.environ.get(SEAL_PORT)
        self._capability_profile = os.environ.get(CAPABILITY_PROFILE_ENV)
        self.directory, self.store = Path(directory).expanduser().resolve(), store
        row = store.db.execute("SELECT MAX(version) FROM config_versions").fetchone()
        self.version = row[0] or 0
        self.snapshots = {}
        for version, data in store.db.execute("SELECT version,data FROM config_versions"):
            snapshot = Snapshot.from_stored(json.loads(data))
            self._check_egress(snapshot)
            self.snapshots[version] = snapshot
        self.current = self.snapshots.get(self.version)
        self._validation_failed = False
        self.reload(initial=True)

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
        if candidate == self.current:
            if self._validation_failed:
                self.record("config_change", f"配置已恢复可用，仍是第 {self.version} 版",
                            {"version": self.version, "recovered": True})
            self._validation_failed = False
            return True
        version = self.version + 1
        with self.store.transaction():
            self.store.db.execute("INSERT INTO config_versions VALUES(?,?)",
                                  (version, candidate.model_dump_json()))
            self.record("config_change", f"配置已换为第 {version} 版", {"version": version}, version=version)
        self.current, self.version = candidate, version
        self.snapshots[version] = candidate
        self._validation_failed = False
        return True

    def record(self, action, summary, detail, outcome="ok", version=None):
        self.store.journal.put(JournalEntry(id=new_id("jr"), at=now(self.current.runtime.timezone if self.current else None), trace_id="system",
            module="core", action=action, summary=summary, detail=detail,
            outcome=outcome, config_version=version or self.version))

    def at(self, version):
        return self.snapshots[version]

    async def watch(self):
        filenames = {*CONFIG_FILENAMES, *(f"{n}.yaml" for n in FILES)}
        async for changes in awatch(self.directory, debounce=150, step=50, recursive=False):
            if any(Path(path).name in filenames for _, path in changes):
                self.reload()


def build(directory, store):
    return ConfigManager(directory, store)
