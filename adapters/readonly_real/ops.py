"""Read bounded user-unit status, TCP listeners, host health, and a redacted journal tail."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
from zoneinfo import ZoneInfo

from pydantic import Field, field_validator

from hypo_agent.ops_notify.disk_usage import inspect_mount_consumers
from hypo_agent.shared.text_budget import fit_text

from . import ReadError
from .config import Settings, Strict

LOCAL_ZONE = ZoneInfo("Asia/Shanghai")
ALLOWED_DISK_PATHS = frozenset({"/", "/home", "/opt", "/var", "/tmp", "/scratch", "/cold"})
# Leave time for the rest of the host status call within Core's 8-second socket timeout.
CONSUMER_SCAN_BUDGET_S = 5.0

SYSTEMCTL, JOURNALCTL, SS = "/usr/bin/systemctl", "/usr/bin/journalctl", "/usr/bin/ss"
PROPERTIES = ("LoadState", "ActiveState", "SubState", "ExecMainStartTimestamp", "NRestarts", "ControlGroup")

# Drop the complete message on credential cues; this also suppresses quoted or adjacent fields.
SECRET = re.compile(
    r"(?i)authorization|\bbearer\b|\bbasic\s+[a-z0-9+/=]+|cookie|token|secret|pass(?:word|phrase|wd)|"
    r"credential|csrf|session[_ -]?id|\b(?:auth|session|pwd|jwt|key)\s*[:=]|"
    r"(?:api|access|client|private|public|ssh|signing)[_ -]?key|"
    r"-----\s*BEGIN|ssh-(?:rsa|ed25519)|(?:^|\W)(?:sk[-_]|gh[pousr]_|github_pat_|xox[baprs]-|AKIA)[\w-]+|"
    r"(?:密码|口令|密钥|令牌)|\b(?:postgres(?:ql)?|mysql|redis|amqps?|mongodb(?:\+srv)?)://"
)
URL = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://\S+")
OPAQUE = re.compile(r"[A-Za-z0-9_+/=-]{24,}")
IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
IPV6 = re.compile(r"\[([a-fA-F0-9]*:[a-fA-F0-9:.]*(?:%[\w.-]+)?)\]|"
                  r"(?<![\w:])((?:[a-fA-F0-9]{0,4}:){2,}[a-fA-F0-9:.]*(?:%[\w.-]+)?)(?![\w:])")
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]")
STATE = re.compile(r"[a-z][a-z0-9-]{0,39}")
TIMESTAMP = re.compile(r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} [A-Za-z0-9+:-]{1,12}")


class InspectArgs(Strict):
    unit: str = Field(min_length=1, max_length=128)
    journal_lines: int = Field(0, ge=0, le=80)


class HostStatusArgs(Strict):
    paths: list[str] = Field(default_factory=lambda: ["/", "/home"], max_length=6)
    include_consumers: bool = False

    @field_validator("paths")
    @classmethod
    def validate_paths(cls, value):
        for item in value:
            if item not in ALLOWED_DISK_PATHS:
                raise ValueError(f"path not allowed: {item}")
        return list(dict.fromkeys(value)) or ["/"]


DIAGNOSTIC_CHARS = 8000
JOURNAL_CHARS = 2000


def safe_ip(address: str) -> str:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return "[redacted-ip]"
    return str(ip) if ip.is_loopback else "[redacted-ip]"


def redact(message, *, mode: str = "strict"):
    if not isinstance(message, str):
        return "[omitted journal message]"
    if mode == "ops_diagnostic":
        # 内部排障模式：保留完整报错、URL、地址与排障细节，仅清理破坏日志行的控制字符。
        cleaned = CONTROL.sub(" ", message).strip()
        return fit_text(cleaned, DIAGNOSTIC_CHARS)
    if CONTROL.search(message) or SECRET.search(message):
        return "[redacted journal message]"
    message = URL.sub("[redacted-url]", message)
    message = IPV6.sub(lambda m: safe_ip(m[1] or m[2]), message)
    return fit_text(OPAQUE.sub("[redacted-value]", IPV4.sub(lambda m: safe_ip(m[0]), message)), JOURNAL_CHARS)


def number(value):
    return int(value) if value.isascii() and value.isdigit() and len(value) <= 10 else None


class Ops:
    def __init__(self, settings: Settings, *, runner=subprocess.run):
        self.units = frozenset(settings.units)
        self.redaction_mode = settings.redaction_mode
        self.runner = runner

    def command(self, argv):
        try:
            result = self.runner(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, timeout=2, check=True,
                                 encoding="utf-8", errors="replace",
                                 env={"PATH": "/usr/bin:/bin", "LC_ALL": "C", "SYSTEMD_COLORS": "0",
                                      "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"})
        except (OSError, subprocess.SubprocessError):
            raise ReadError("ops_read_unavailable") from None
        return result.stdout

    def sockets(self, group):
        if not group or not group.startswith("/") or group == "/":
            return {"state": "no_service_cgroup", "tcp": []}
        try:
            output = self.command([SS, "-Hltn", "--cgroup"])
        except ReadError:
            return {"state": "unavailable", "tcp": []}
        ports = set()
        for line in output.splitlines():
            fields = line.split()
            cgroup = next((f.removeprefix("cgroup:") for f in fields if f.startswith("cgroup:")), "")
            if len(fields) < 6 or not (cgroup == group or cgroup.startswith(group + "/")):
                continue
            address, _, raw_port = fields[3].rpartition(":")
            port = number(raw_port)
            if port and port <= 65535:
                ip = address.removeprefix("[").removesuffix("]")
                shown = ip if (ip == "*" or self.redaction_mode == "ops_diagnostic") else safe_ip(ip)
                ports.add((port, shown))
        return {"state": "observed", "tcp": [{"port": port, "address": address} for port, address in sorted(ports)]}

    def journal(self, unit, lines):
        if not lines:
            return {"state": "not_requested", "lines": []}
        try:
            output = self.command([JOURNALCTL, "--user", "--quiet", "--no-pager", "--unit", unit,
                                   "--lines", str(lines), "--output=json", "--output-fields=MESSAGE"])
        except ReadError:
            return {"state": "unavailable", "lines": []}
        result = []
        for line in output.splitlines()[-lines:]:
            try:
                entry = json.loads(line)
                if not isinstance(entry, dict):
                    continue
                raw_ts = entry.get("__REALTIME_TIMESTAMP")
                ts = int(raw_ts) if isinstance(raw_ts, str) and re.fullmatch(r"[0-9]{1,17}", raw_ts) else None
                result.append({"timestamp_us": ts, "message": redact(entry.get("MESSAGE"), mode=self.redaction_mode)})
            except ValueError:
                continue
        return {"state": "observed", "lines": result}

    def inspect(self, args: InspectArgs):
        unit = args.unit
        if unit not in self.units:
            raise ReadError("ops_unit_not_allowed", 403)
        output = self.command([SYSTEMCTL, "--user", "--no-pager", "show", *(
            f"--property={field}" for field in PROPERTIES), "--", unit])
        props = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
        load = props.get("LoadState", "")
        if load == "not-found":
            raise ReadError("ops_unit_not_found", 404)
        if not all(STATE.fullmatch(props.get(field, "")) for field in ("LoadState", "ActiveState", "SubState")):
            raise ReadError("ops_invalid_status")
        started = props.get("ExecMainStartTimestamp", "")
        return {"unit": unit, "load_state": load, "active_state": props["ActiveState"], "sub_state": props["SubState"],
                "started_at": started if TIMESTAMP.fullmatch(started) else None,
                "restart_count": number(props.get("NRestarts", "")),
                "listeners": self.sockets(props.get("ControlGroup")), "journal": self.journal(unit, args.journal_lines)}

    def host_status(self, args: HostStatusArgs):
        disks = []
        unreadable_mounts = []
        used_by_mount: dict[str, int] = {}
        seen_devs: set[int] = set()
        for mount in args.paths:
            try:
                dev = os.stat(mount).st_dev
                if dev in seen_devs:
                    continue
                usage = shutil.disk_usage(mount)
            except OSError:
                unreadable_mounts.append(mount)
                continue
            seen_devs.add(dev)
            used_by_mount[mount] = usage.used
            total_gb = round(usage.total / (1024 ** 3), 2)
            used_gb = round(usage.used / (1024 ** 3), 2)
            free_gb = round(usage.free / (1024 ** 3), 2)
            used_pct = round(usage.used * 100.0 / usage.total, 1) if usage.total else 0.0
            disks.append({
                "mount": mount,
                "total_gb": total_gb,
                "used_gb": used_gb,
                "free_gb": free_gb,
                "used_pct": used_pct,
            })
        if args.include_consumers and disks:
            with ThreadPoolExecutor(max_workers=len(disks)) as pool:
                futures = [
                    (entry, pool.submit(inspect_mount_consumers, entry["mount"],
                                        timeout_s=CONSUMER_SCAN_BUDGET_S, used_bytes=used_by_mount[entry["mount"]]))
                    for entry in disks
                ]
                for entry, future in futures:
                    entry["consumers"] = future.result()

        memory = None
        try:
            mem_kb: dict[str, int] = {}
            for line in Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore").splitlines():
                key, _, rest = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    parts = rest.split()
                    if parts and parts[0].isdigit():
                        mem_kb[key] = int(parts[0])
            if "MemTotal" in mem_kb and "MemAvailable" in mem_kb and mem_kb["MemTotal"] > 0:
                total = mem_kb["MemTotal"]
                avail = mem_kb["MemAvailable"]
                memory = {
                    "total_gb": round(total / (1024 ** 2), 2),
                    "available_gb": round(avail / (1024 ** 2), 2),
                    "used_pct": round((total - avail) * 100.0 / total, 1),
                }
        except OSError:
            pass

        uptime_hours = None
        try:
            raw_up = Path("/proc/uptime").read_text(encoding="utf-8").split()[0]
            uptime_hours = round(float(raw_up) / 3600.0, 1)
        except (OSError, ValueError, IndexError):
            pass

        load_avg = None
        try:
            load_avg = [round(v, 2) for v in os.getloadavg()]
        except OSError:
            pass

        return {
            "source": "host_status",
            "hostname": socket.gethostname(),
            "as_of": datetime.now(LOCAL_ZONE).isoformat(timespec="seconds"),
            "disks": disks,
            "unreadable_mounts": unreadable_mounts,
            "memory": memory,
            "load_avg": load_avg,
            "uptime_hours": uptime_hours,
        }
