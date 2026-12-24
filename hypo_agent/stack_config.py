"""Validate a profile and plan the local processes it owns."""
from dataclasses import dataclass
import os
from pathlib import Path
import socket
import subprocess
import tempfile

import httpx

from hypo_agent.brand import profile_path
from hypo_agent.config import ConfigLoadError, load
from hypo_agent.config.adapter_profile import adapter_settings
from hypo_agent.config.adapter_specs import (
    QQBotSpec,
    QQSpec,
    WechatSpec,
    resolve_adapter_token,
    resolve_adapter_url,
)
from hypo_agent.config.loader import REPO_DIR, expand_env, read_yaml, validate
from hypo_agent.config.models import Channel
from hypo_agent.config.runtime import ADAPTER_PORTS
from hypo_agent.core.seed import initial_records
from hypo_agent.core.web import dist_directory, local_http_url
from hypo_agent.schema import AgentError, PresetsResponse
from hypo_agent.seed.service import SeedService
from hypo_agent.store import Store


@dataclass
class Service:
    name: str
    host: str
    port: int
    args: list[str]
    channels: tuple[Channel, ...] = ()

    @property
    def url(self):
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}"


@dataclass
class Check:
    level: str
    message: str


def adapter_spec(name, directory, process, channels, data_dir, client, checks, probe_sources):
    if name == "sim":
        path = Path(process.presets_file or REPO_DIR / "adapters/sim/presets.yaml")
        raw = read_yaml(path)
        if profile_path(directory).is_file():
            raw = expand_env(raw, path.name)
        if not isinstance(raw, dict) or not isinstance(raw.get("channels"), dict):
            raise AdapterPlanError("模拟器 presets 文件需要 channels 映射")
        bound = [channel for channel in channels.values() if channel.kind == "simulated"]
        for channel in bound:
            spec = raw["channels"].get(channel.id, {"places": [], "senders": []})
            validate(PresetsResponse, spec, path.name, profile=True)
        return ["--presets", str(path), "--files-dir", str(data_dir / "files")], bound

    if name == "qqbot":
        model = QQBotSpec
    elif name == "wechat":
        model = WechatSpec
    else:
        model = QQSpec

    path = process.config_file or directory / f"{name}.yaml"
    spec = adapter_settings(path, model, directory)
    ids = [binding.channel_id for binding in spec.channels]
    if any(identifier not in channels for identifier in ids):
        raise AdapterPlanError("适配器绑定了未登记的渠道")
    bound = [channels[identifier] for identifier in ids]
    if name == "qq":
        for binding in spec.channels:
            binding.check_role(channels[binding.channel_id].seen_from)
    args = [f"--{name}-config", str(path)]
    if name == "qqbot":
        args.extend(("--files-dir", str(data_dir / "files")))
        if bound[0].seen_from != "assistant" or not bound[0].token.strip():
            raise AdapterPlanError("QQ Bot 渠道需要 seen_from: assistant 和渠道令牌")
        env_file = spec.channels[0].credentials_env_file
        if not all(os.environ.get(key) for key in ("QQ_APP_ID", "QQ_CLIENT_SECRET")) and not (
                env_file and (Path(path).parent / env_file).is_file()):
            checks.append(Check("FAIL", "QQ Bot 需要 QQ_APP_ID、QQ_CLIENT_SECRET 或凭据文件"))
        else:
            checks.append(Check("PASS", "QQ Bot 已配置凭据来源，网关状态可在启动后查看"))
    else:
        url = local_http_url(resolve_adapter_url(name, spec))
        if url is None:
            raise AdapterPlanError("上游服务需要使用本机 HTTP(S) 地址")
        if probe_sources:
            targets = [binding.account for binding in spec.channels]
            source_check(name, url, client, checks, targets, resolve_adapter_token(name, spec))
    return args, bound


def source_check(name, url, client, checks, targets, token=None):
    title = {"wechat": "Hypo-WeChat", "qq": "Hypo-QQ"}[name]
    try:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        response = client.get(str(url).rstrip("/") + "/v1/health", headers=headers)
        if response.status_code in (401, 403):
            checks.append(Check("FAIL", f"{title} HTTP {response.status_code}，只读令牌缺失、错误或权限不足"))
        elif response.is_success:
            health = response.json()
            accounts = health.get("accounts", {}) if isinstance(health, dict) else {}
            unready = []
            for target in targets:
                item = accounts.get(target) if isinstance(accounts, dict) else None
                if not isinstance(item, dict) or item.get("state") not in ("live", "catchup", "initial_import"):
                    unready.append(target)
            if unready:
                checks.append(Check("WARN", f"{title} 未就绪账号：{'、'.join(unready)}。请检查账号绑定和登录状态"))
            elif targets:
                checks.append(Check("PASS", f"{title} 目标账号均已登录"))
        else:
            checks.append(Check("WARN", f"{title} 健康接口返回 HTTP {response.status_code}。请检查服务配置"))
    except (httpx.HTTPError, ValueError):
        checks.append(Check("WARN", f"{title} 健康接口不可用。请启动服务并检查地址"))


def plan(snapshot, directory, data_dir, client, checks, probe_sources):
    core = Service("core", snapshot.runtime.host, snapshot.runtime.port,
                   ["-m", "hypo_agent", "--config-dir", str(directory), "--data-dir", str(data_dir)])
    services = [core]
    channels = {channel.id: channel for channel in snapshot.channels.channels}
    assigned = set()
    for name in ADAPTER_PORTS:
        process = getattr(snapshot.adapters, name)
        if not process.enabled:
            continue
        try:
            flags, bound = adapter_spec(name, directory, process, channels, data_dir, client, checks, probe_sources)
            active = tuple(channel for channel in bound if channel.enabled)
            if not active:
                raise AdapterPlanError("至少要绑定一个已启用的渠道")
            for channel in active:
                url = local_http_url(channel.endpoint)
                if (url is None or url.scheme != "http" or url.host not in {"localhost", "127.0.0.1"}
                        or url.port != process.port
                        or url.raw_path.rstrip(b"/") != f"/{channel.id}".encode()
                        or not channel.token.strip()):
                    raise AdapterPlanError("启用的渠道需要匹配适配器端口、路径 /<channel_id> 和非空令牌")
                if (channel.kind == "simulated") != (name == "sim") or channel.id in assigned:
                    raise AdapterPlanError("渠道类型与适配器不符，或渠道被多个适配器绑定")
                assigned.add(channel.id)
        except ConfigLoadError as exc:
            checks.append(Check("FAIL", f"{name}：{exc}"))
            continue
        except AdapterPlanError as exc:
            checks.append(Check("FAIL", f"{name}：{exc}"))
            continue
        except ValueError:
            checks.append(Check("FAIL", f"{name} 配置无法解析。请检查适配器和本地客户端配置"))
            continue
        except OSError:
            checks.append(Check("FAIL", f"{name} 配置无法读取。请检查文件与权限"))
            continue
        args = ["-m", f"adapters.{name}", "--config-dir", str(directory),
                "--data-dir", str(data_dir / name), "--core-url", core.url,
                "--port", str(process.port), *flags]
        services.append(Service(name, "127.0.0.1", process.port, args, active))
    if len({service.port for service in services}) != len(services):
        checks.append(Check("FAIL", "Core 和适配器的监听端口必须互不相同"))
    return services


class AdapterPlanError(ValueError):
    """A fixed diagnostic safe to include in the support bundle."""


def port_available(host, port):
    try:
        for family, kind, proto, _, address in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
            with socket.socket(family, kind, proto) as sock:
                if os.name == "posix":
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(address)
        return True
    except OSError:
        return False


def pi_checks(runtime, data_dir, checks):
    if runtime.backend != "pi":
        checks.append(Check("PASS", "模拟后端可直接运行"))
        return
    if not runtime.pi_auto_start:
        directory = runtime.pi_sessions_dir or data_dir / "pi-sessions"
        uds = runtime.pi_socket or (Path(directory) / "host.sock" if not runtime.pi_endpoint else None)
        try:
            transport = httpx.HTTPTransport(uds=str(uds)) if uds else None
            with httpx.Client(transport=transport, timeout=1, trust_env=False) as client:
                ready = client.get((runtime.pi_endpoint if not uds else "http://localhost").rstrip("/") +
                                   "/health").json() == {"ok": True, "backend": "pi"}
        except (httpx.HTTPError, ValueError):
            ready = False
        checks.append(Check("PASS" if ready else "FAIL", "Pi Host 可用" if ready else
                            "Pi Host 未就绪。请启动独立 Pi Host 或配置 pi_auto_start"))
        return

    if not runtime.pi_socket and not runtime.pi_endpoint:
        directory = Path(runtime.pi_sessions_dir or data_dir / "pi-sessions").expanduser()
        size = len(str((directory / "host.sock").resolve()).encode("utf-8"))
        if size > 100:
            checks.append(Check("WARN", f"Pi Host 默认 Unix socket 路径为 {size} 字节，超过 100 字节。"
                                "请缩短 --profile 或 HYPO_PI_SESSIONS_DIR 路径，或显式配置 TCP 地址 pi_endpoint"))

    try:
        version = subprocess.run(["node", "--version"], capture_output=True, text=True, timeout=3, check=True)
        node_ok = int(version.stdout.removeprefix("v").split(".")[0]) >= 24
    except (OSError, ValueError, subprocess.SubprocessError):
        node_ok = False
    if not node_ok:
        checks.append(Check("FAIL", "Pi Host 需要 Node.js 24 或更新版本"))
    host = REPO_DIR / "pi_host"
    if not (REPO_DIR / "scripts/start-pi-host.sh").is_file() or not (host / "src/main.ts").is_file() or not all(
            (host / "node_modules" / name / "package.json").is_file()
            for name in ("@earendil-works/pi-coding-agent", "yaml")):
        checks.append(Check("FAIL", "Pi Host 自启动需要源码和依赖。请执行 npm --prefix pi_host ci"))
    elif node_ok:
        checks.append(Check("PASS", "Pi Host 自启动依赖齐全"))


def model_checks(snapshot, checks):
    judges = snapshot.judges
    routes = [("judges", judges), *((f"judges.fallbacks[{index}]", route)
                                    for index, route in enumerate(judges.fallbacks))]
    if judges.implementation in {"openai_chat", "openai_responses", "decisions", "gemini_decisions"} and (
            not judges.endpoint or not judges.model):
        checks.append(Check("FAIL", "请为真实判断器设置 judges.endpoint 和 judges.model"))
    if judges.implementation != "fake" and not (judges.api_key_env or judges.api_key_file):
        checks.append(Check("FAIL", "请为真实判断器配置 judges.api_key_env 或 judges.api_key_file"))
    if judges.implementation == "fake" and judges.fixture and not Path(judges.fixture).is_file():
        checks.append(Check("FAIL", "找不到 judges.fixture。请检查判断器样例路径"))
    if judges.implementation == "fake":
        routes = []
    if snapshot.runtime.backend == "pi":
        routes.extend((f"runtime.pi_compat_providers[{index}]", route)
                      for index, route in enumerate(snapshot.runtime.pi_compat_providers))
    for location, route in routes:
        if route.api_key_file and Path(route.api_key_file).is_file():
            continue
        if route.api_key_env and not os.environ.get(route.api_key_env):
            checks.append(Check("FAIL", f"{location} 需要环境变量 {route.api_key_env} 或可用密钥文件"))
        elif route.api_key_file and not route.api_key_env:
            checks.append(Check("FAIL", f"{location} 的密钥文件不存在"))


def check_setup(directory, data_dir, *, managed=(), probe_sources=True):
    checks = []
    try:
        snapshot = load(directory)
    except ConfigLoadError as exc:
        return None, [], [Check("FAIL", str(exc))]
    checks.append(Check("PASS", "配置字段与渠道引用校验通过"))
    try:
        external = profile_path(directory).is_file()
        records = initial_records(snapshot.runtime.seed_dir, external=external)
        with tempfile.TemporaryDirectory(prefix="hypo-doctor-") as temporary:
            store = Store(temporary, db_path=Path(temporary) / "core.db")
            try:
                SeedService(store).apply_records(records)
            finally:
                store.close()
        checks.append(Check("PASS", "首次启动资料校验通过"))
    except (AgentError, OSError, ValueError):
        checks.append(Check("FAIL", "首次启动资料校验失败。请核对 seed 路径、资料字段、联系人与主任"))
    with httpx.Client(timeout=1, trust_env=False) as client:
        services = plan(snapshot, directory, data_dir, client, checks, probe_sources)
    for service in services:
        if (service.name, service.port) in managed:
            checks.append(Check("PASS", f"{service.name} 端口 {service.port} 由本配置托管"))
        elif port_available(service.host, service.port):
            checks.append(Check("PASS", f"{service.name} 端口 {service.port} 可用"))
        else:
            checks.append(Check("FAIL", f"{service.name} 端口 {service.port} 已占用。请调整端口或停止占用进程"))
    pi_checks(snapshot.runtime, data_dir, checks)
    model_checks(snapshot, checks)
    if dist_directory(snapshot.runtime):
        checks.append(Check("PASS", "Core 可托管已构建的控制台"))
    else:
        checks.append(Check("WARN", "控制台静态文件缺失。请执行 pnpm --dir console_web build，或设置 console_dist_dir"))
    return snapshot, services, checks
