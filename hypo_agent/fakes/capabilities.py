"""样例业务端：可选独立持久化，模拟核心重启后按编号查询。"""
from copy import deepcopy
from pathlib import Path
import json
import sqlite3
import yaml
from hypo_agent.schema import AgentError


class FixtureTransport:
    def __init__(self, root, state_dir=None):
        self.root = (Path(root) / "capabilities").resolve()
        self.results = {}
        self.state_path = Path(state_dir) / "fixture-capabilities.db" if state_dir else None
        if self.state_path:
            with sqlite3.connect(self.state_path) as db:
                db.execute("CREATE TABLE IF NOT EXISTS calls (id TEXT PRIMARY KEY, fingerprint TEXT, result TEXT)")

    def _load(self, cap_id):
        if self.state_path:
            with sqlite3.connect(self.state_path) as db:
                row = db.execute("SELECT fingerprint,result FROM calls WHERE id=?", (cap_id,)).fetchone()
                return (row[0], json.loads(row[1])) if row else None
        return self.results.get(cap_id)

    async def call(self, capability, cap_id, args):
        fingerprint = json.dumps([capability.id, args], sort_keys=True, ensure_ascii=False)
        old = self._load(cap_id)
        if old:
            if old[0] != fingerprint:
                raise AgentError("duplicate", "同一能力调用编号的参数不一致")
            return deepcopy(old[1])
        filename = capability.transport.endpoint or f"{capability.id}.yaml"
        path = (self.root / filename).resolve()
        if not path.is_relative_to(self.root):
            raise AgentError("forbidden", "能力样例不能读取目录之外的文件")
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        result = deepcopy(data.get("data", {}))
        if capability.effect in ("write", "act"):
            result.update(cap_id=cap_id, args=deepcopy(args))
        if capability.id == "booking.lessons.create":
            result["lesson_id"] = f"lesson_{cap_id}"
        if self.state_path:
            with sqlite3.connect(self.state_path) as db:
                db.execute("INSERT INTO calls VALUES(?,?,?)", (cap_id, fingerprint, json.dumps(result)))
        self.results[cap_id] = (fingerprint, deepcopy(result))
        return result

    async def query(self, cap_id):
        saved = self._load(cap_id)
        return deepcopy(saved[1]) if saved else None
