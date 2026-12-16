"""Run a local stack and track only processes created by the CLI."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

import httpx
from pydantic import Field, ValidationError

from hypo_agent.schema import Model
from .stack_config import Service


class StackError(RuntimeError):
    pass


class Process(Model):
    name: str
    host: str
    port: int = Field(ge=1, le=65535)
    pid: int = Field(gt=1)
    started: str

    @property
    def url(self):
        return Service(self.name, self.host, self.port, []).url


class State(Model):
    profile: str
    processes: list[Process] = Field(default_factory=list)


def process_start(pid):
    """A matching PID alone is insufficient to signal a process."""
    if sys.platform == "linux":
        try:
            raw = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            if raw[0] not in {"Z", "X"} and int(raw[2]) == pid and int(raw[3]) == pid:
                boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
                return f"{boot}:{raw[19]}"
        except (OSError, IndexError, ValueError):
            return None
        return None
    try:
        raw = subprocess.check_output(
            ["/bin/ps", "-p", str(pid), "-o", "pgid=", "-o", "stat=", "-o", "lstart="],
            stderr=subprocess.DEVNULL, text=True, timeout=2,
        ).strip().split(maxsplit=2)
        if len(raw) == 3 and raw[0] == str(pid) and not raw[1].startswith("Z"):
            return raw[2]
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def alive(process):
    return process_start(process.pid) == process.started


class Stack:
    def __init__(self, profile, data):
        self.profile, self.data = profile, data
        self.path = data / "run" / "stack.json"
        self.logs = data / "logs"
        self.children = {}

    @contextmanager
    def lock(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.path.parent / ".stack.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise StackError("另一条命令正在启停此数据目录") from None
            yield

    def read(self):
        try:
            state = State.model_validate_json(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return State(profile=str(self.profile))
        except (ValidationError, OSError, UnicodeError):
            raise StackError("stack.json 无法读取或格式错误。请核对运行目录") from None
        if state.profile != str(self.profile):
            raise StackError("该数据目录由另一套配置托管。请核对 --profile 与 --data-dir")
        if any(process.name not in {"core", "sim", "wechat", "qqbot", "qq"}
               or process.host not in {"127.0.0.1", "::1", "localhost"} for process in state.processes):
            raise StackError("stack.json 含未知进程或监听地址")
        return state

    def write(self, state):
        if not state.processes:
            self.path.unlink(missing_ok=True)
            return
        fd, temporary = tempfile.mkstemp(prefix=".stack-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                output.write(state.model_dump_json(indent=2) + "\n")
            os.replace(temporary, self.path)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def launch(self, service):
        self.logs.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.logs / f"{service.name}.process.log",
                     os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "ab", buffering=0) as log:
            env = dict(os.environ, PYTHONUNBUFFERED="1")
            env.pop("HYPO_AGENT_DB_PATH", None)
            child = subprocess.Popen([sys.executable, *service.args], env=env, stdin=subprocess.DEVNULL,
                                     stdout=log, stderr=subprocess.STDOUT, start_new_session=True, umask=0o077)
        started = process_start(child.pid)
        if not started:
            child.kill()
            child.wait()
            raise StackError(f"{service.name} 进程未能启动。请运行 logs")
        self.children[child.pid] = child
        return Process(name=service.name, host=service.host, port=service.port, pid=child.pid, started=started)

    def wait_ready(self, processes, services, *, timeout=20):
        waiting = {process.name: (process, service) for process, service in zip(processes, services, strict=True)}
        with httpx.Client(timeout=.5, trust_env=False) as client:
            deadline = time.monotonic() + timeout
            while waiting and time.monotonic() < deadline:
                for name, (process, service) in list(waiting.items()):
                    if self.children[process.pid].poll() is not None:
                        raise StackError(f"{name} 启动失败。请运行 logs")
                    if service_ready(client, process, service.channels):
                        waiting.pop(name)
                if waiting:
                    time.sleep(.1)
        if waiting:
            raise StackError(f"等待 {'、'.join(waiting)} 就绪超时。请运行 logs")

    def stop(self, state):
        active = [process for process in reversed(state.processes) if alive(process)]
        for process in active:
            send_signal(process, signal.SIGTERM)
        remaining = self.wait_stopped(active, timeout=7)
        for process in remaining:
            send_signal(process, signal.SIGKILL)
        state.processes = self.wait_stopped(remaining, timeout=3)
        self.write(state)
        if state.processes:
            raise StackError("部分进程仍在运行，已保留 stack.json 供再次执行 down")

    def wait_stopped(self, processes, *, timeout):
        deadline = time.monotonic() + timeout
        while True:
            remaining = [process for process in processes if alive(process)]
            if not remaining or time.monotonic() >= deadline:
                break
            time.sleep(.1)
        for process in processes:
            if (child := self.children.get(process.pid)) is not None:
                child.poll()
        return remaining

    def start(self, state, services):
        state.processes.clear()
        try:
            for service in services:
                state.processes.append(self.launch(service))
                self.write(state)
                if service.name == "core":
                    self.wait_ready(state.processes, [service])
            self.wait_ready(state.processes, services)
        except (Exception, KeyboardInterrupt):
            self.stop(state)
            raise


def send_signal(process, sig):
    try:
        if alive(process):
            os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass


def probe(client, process, channel=None):
    path = "/health" if channel is None else f"/{channel.id}/v1/health"
    headers = {} if channel is None else {"Authorization": f"Bearer {channel.token}"}
    try:
        response = client.get(process.url + path, headers=headers)
        if response.is_success and isinstance(payload := response.json(), dict):
            ok = payload.get("ok")
            return ok if isinstance(ok, bool) else None
    except (httpx.HTTPError, ValueError):
        pass
    return None


def service_ready(client, process, channels):
    if process.name == "core":
        return probe(client, process) is True
    return bool(channels) and all(probe(client, process, channel) is not None for channel in channels)
