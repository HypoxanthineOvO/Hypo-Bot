import os
import subprocess
import sys
import time
from .framework import ROOT


def spawn(self, command, label):
    log = (self.root / f"{label}.log").open("w+")
    self.logs.append(log)
    env = os.environ.copy()
    env.pop("HYPO_AGENT_DB_PATH", None)
    process = subprocess.Popen([sys.executable, "-m", *command], cwd=ROOT, env=env,
                               stdout=log, stderr=subprocess.STDOUT)
    self.processes.append(process)
    return process


def start_core(self):
    self.core_process = self.spawn(["hypo_agent", "--config-dir", str(self.config_dir),
        "--data-dir", str(self.data), "--port", str(self.core_port)], "core")
    self.wait(lambda: self.get("/v1/console/facets"), seconds=15, infrastructure=True)


def __enter__(self):
    import yaml
    settings_path = self.case_dir / "simulator.yaml"
    settings = yaml.safe_load(settings_path.read_text()) if settings_path.exists() else {}
    try:
        self.spawn(["adapters.sim", "--config-dir", str(self.config_dir), "--data-dir", str(self.data / "sim"),
            "--core-url", self.core_url, "--port", str(self.sim_port),
            "--send-delay-s", str(settings.get("send_delay_s", 0))], "sim")
        self.wait(lambda: self.sim_get("sim_qq", "/v1/health"), seconds=15, infrastructure=True)
        self.start_core()
        return self
    except BaseException:
        self.__exit__()
        raise


def __exit__(self, *args):
    for process in reversed(self.processes):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
    self.client.close()
    for log in self.logs:
        log.close()
    self.temp.cleanup()


def wait(self, predicate, seconds=5, infrastructure=False):
    deadline, last_error = time.monotonic() + seconds, None
    while time.monotonic() < deadline:
        try:
            value = predicate()
            if value:
                return value
        except Exception as exc:
            last_error = exc
        time.sleep(.05)
    if infrastructure:
        tails = []
        for log in self.logs:
            log.flush(); log.seek(0)
            tails.append(log.read()[-2000:])
        raise RuntimeError(f"场景进程启动失败：{last_error}\n" + "\n".join(tails))
    raise AssertionError(f"等待预期状态超时：{last_error or '条件未满足'}")


def restart_core(self):
    self.core_process.kill()
    self.core_process.wait(timeout=5)
    self.start_core()
