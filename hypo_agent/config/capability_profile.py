"""核心启动、热载和切换预检共用的能力与执行器档位校验。"""

from urllib.parse import urlsplit

from hypo_agent.schema.base import READONLY_PRIVATE

DEFAULT_CAPABILITY_PROFILE = "live"
LEGACY_CAPABILITY_PROFILES = ("fixture", "readonly_real")
CAPABILITY_PROFILES = ("live", "readonly_real", "fixture")
CAPABILITY_PROFILE_ENV = "HYPO_AGENT_OBSERVATION_CAPABILITY_PROFILE"


def _valid_endpoint(transport):
    try:
        url = urlsplit(transport.endpoint or "")
        return (url.scheme in ("http", "https") and bool(url.hostname)
                and url.username is None and url.password is None and not url.fragment)
    except ValueError:
        return False


def check_legacy_observation(snapshot, *, profile: str = "fixture") -> list[str]:
    """老观察期档位校验（fixture / readonly_real），要求执行机器为空。"""
    if profile not in LEGACY_CAPABILITY_PROFILES:
        return ["老观察期能力档位无效，应为 fixture 或 readonly_real"]
    problems = []
    for cap in snapshot.capabilities.capabilities:
        if cap.transport.type == "fixture":
            continue
        if profile != "readonly_real":
            problems.append(f"能力 {cap.id} 的传输是 {cap.transport.type}，观察期只允许 fixture 假实现")
            continue
        if cap.effect != "read":
            problems.append(f"能力 {cap.id} 必须设为只读")
            continue
        if cap.transport.type != "http" or not cap.transport.unix_socket or not _valid_endpoint(cap.transport):
            problems.append(f"能力 {cap.id} 必须配置 HTTP 端点及私有 Unix socket")
        if not cap.supports_status_query:
            problems.append(f"能力 {cap.id} 必须支持按 cap_id 查询状态")
        if not any(label.info_class == READONLY_PRIVATE for label in cap.labels):
            problems.append(f"能力 {cap.id} 缺少 readonly_private（仅本人）标签")
    if snapshot.executors.machines:
        problems.append("executors.yaml 不为空，观察期不能登记执行机器")
    return problems


def check_live_profile(snapshot) -> list[str]:
    """默认新档位（live）：校验能力登记、执行机器配置与对外防泄密。"""
    problems: list[str] = []
    for cap in snapshot.capabilities.capabilities:
        if cap.transport.type == "fixture":
            problems.append(f"能力 {cap.id} 使用 fixture，live 档位只允许真实传输")
        elif not _valid_endpoint(cap.transport):
            problems.append(f"能力 {cap.id} 必须配置不含凭据的 HTTP(S) 端点")

    gate = getattr(snapshot, "gate", None)
    if gate is not None and not getattr(gate, "block_external_secrets", True):
        problems.append("gate.block_external_secrets 必须保持开启，防止向外部泄露具体密钥")

    executors = snapshot.executors
    seen_machines: set[str] = set()
    for machine in executors.machines:
        name = getattr(machine, "machine", "")
        if not name or not isinstance(name, str):
            problems.append("executors.yaml 存在缺少 machine 名称的条目")
            continue
        if name in seen_machines:
            problems.append(f"executors.yaml 存在重复机器名：{name}")
        seen_machines.add(name)
        if getattr(machine, "transport", "local") == "ssh" and not getattr(machine, "ssh_host", None):
            problems.append(f"SSH 执行机器 {name} 缺少 ssh_host")

    budget = getattr(executors, "budget", None)
    if budget is not None:
        if budget.max_steps is not None and not (1 <= budget.max_steps <= 10000):
            problems.append("executors.budget.max_steps 必须为空或在 1–10000 之间")
        if budget.timeout_s is not None and budget.timeout_s < 10:
            problems.append("executors.budget.timeout_s 必须为空或至少 10 秒")
        if not (1 <= budget.max_concurrent <= 20):
            problems.append("executors.budget.max_concurrent 必须在 1–20 之间")

    return problems


def check_capabilities(snapshot, *, profile: str = DEFAULT_CAPABILITY_PROFILE) -> list[str]:
    if profile not in CAPABILITY_PROFILES:
        return ["能力档位无效，应为 live、readonly_real 或 fixture"]
    if profile == "live":
        return check_live_profile(snapshot)
    return check_legacy_observation(snapshot, profile=profile)
