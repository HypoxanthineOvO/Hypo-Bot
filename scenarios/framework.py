"""只启动自己的两个进程，端口和所有运行数据都隔离。"""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def merge(base, override):
    if not isinstance(base, dict) or not isinstance(override, dict):
        return override
    result = dict(base)
    for key, value in override.items():
        result[key] = merge(result[key], value) if key in result else value
    return result


class Harness:
    from .processes import spawn, start_core, __enter__, __exit__, wait, restart_core
    from .client import get, post, sim_get, message, trace, done

    def __init__(self, case_dir, keep_data=None):
        self.case_dir = Path(case_dir)
        self.temp = tempfile.TemporaryDirectory(prefix="hypo-scenario-")
        self.root = Path(self.temp.name)
        self.data = Path(keep_data).resolve() if keep_data else self.root / "data"
        self.data.mkdir(parents=True, exist_ok=True)
        self.core_port, self.sim_port = free_port(), free_port()
        while self.sim_port == self.core_port:
            self.sim_port = free_port()
        self.core_url, self.sim_url = [f"http://127.0.0.1:{p}" for p in (self.core_port, self.sim_port)]
        self.processes, self.logs = [], []
        self.client = httpx.Client(timeout=5)
        self.prepare()

    def prepare(self):
        self.config_dir, self.fixture_dir = self.root / "config", self.root / "fixtures"
        shutil.copytree(ROOT / "config", self.config_dir)
        shutil.copytree(ROOT / "fixtures", self.fixture_dir)
        if (self.case_dir / "fixtures").exists():
            shutil.copytree(self.case_dir / "fixtures", self.fixture_dir, dirs_exist_ok=True)
        overrides = yaml.safe_load((self.case_dir / "config.yaml").read_text()) or {}
        for name, changes in overrides.items():
            path = self.config_dir / f"{name}.yaml"
            data = merge(yaml.safe_load(path.read_text()), changes)
            path.write_text(yaml.safe_dump(data, allow_unicode=True))
        channels = yaml.safe_load((self.config_dir / "channels.yaml").read_text())
        for channel in channels["channels"]:
            channel["endpoint"] = f"{self.sim_url}/{channel['id']}"
        (self.config_dir / "channels.yaml").write_text(yaml.safe_dump(channels))
        self.channels = {c["id"]: c for c in channels["channels"]}
        runtime = yaml.safe_load((self.config_dir / "runtime.yaml").read_text())
        runtime.update(test_hooks=True, port=self.core_port, fixtures_dir=str(self.fixture_dir),
                       seed_dir=str(self.fixture_dir / "seed-demo"))
        (self.config_dir / "runtime.yaml").write_text(yaml.safe_dump(runtime))
        judges = yaml.safe_load((self.config_dir / "judges.yaml").read_text())
        judges["fixture"] = str(self.fixture_dir / "judge.yaml")
        (self.config_dir / "judges.yaml").write_text(yaml.safe_dump(judges))
