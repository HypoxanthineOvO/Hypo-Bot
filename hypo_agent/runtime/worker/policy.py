"""后台执行委派的机器选型、模型档位与不可逆红线规则。"""
from __future__ import annotations

from hypo_agent.config.runtime import ExecutorsConfig, Machine, ModelProfile, default_model_profiles
from hypo_agent.schema import AgentError, Executor

# 可逆办公操作和符合授权规则的配置更新遵循相应策略。
REDLINE_ACTIONS = frozenset({
    "delete_data", "auth_secret_change", "core_code_deploy", "service_restart", "vault_access",
    "spend_money", "external_secret_transfer",
})

HARD_REDLINE_ACTIONS = (
    "delete_data", "auth_secret_change", "spend_money", "external_secret_transfer",
)
PROPOSAL_ACTION_KINDS = HARD_REDLINE_ACTIONS + (
    "vault_access", "config_change", "service_restart", "data_write", "office_write", "other", "core_code_deploy",
)

DELEGATABLE_FIX_ACTIONS = frozenset({
    "config_change", "data_write", "service_restart", "core_code_deploy",
})
OWNER_FIX_ACTIONS = DELEGATABLE_FIX_ACTIONS | {"other", "office_write"}


def _expected_driver(cfg: ExecutorsConfig, executor: Executor) -> str | None:
    if executor.kind == "zcode":
        return "zcode"
    if executor.profile and executor.profile in cfg.model_profiles:
        return cfg.model_profiles[executor.profile].driver
    if executor.kind in ("pi_worker", "agy_acp"):
        return executor.kind
    if executor.kind == "acp" and any(p.driver == "acp" for p in cfg.model_profiles.values()):
        return "acp"
    if executor.kind in ("acp", "codex", "pipeline"):
        return "codex"
    return None


def resolve_machine(cfg: ExecutorsConfig, executor: Executor, *, from_owner: bool) -> Machine:
    candidates = list(cfg.machines)
    wanted_driver = _expected_driver(cfg, executor)
    if executor.kind == "pi_worker" and not executor.machine:
        candidates = [m for m in candidates if m.transport == "local" and "pi_worker" in m.drivers]
        if not candidates:
            candidates = [Machine(machine="pi-local", drivers=["pi_worker"])]
    if not candidates:
        raise AgentError("unavailable", "当前未配置可执行机器（executors.yaml 为空）")
    machine_name = executor.machine
    if not machine_name:
        if wanted_driver:
            by_driver = [m for m in candidates if not m.drivers or wanted_driver in m.drivers]
            if by_driver:
                candidates = by_driver
        scoped = [m for m in candidates if from_owner or m.scope == "public_service"]
        candidates = scoped or candidates
        # Prefer local execution machines when no specific remote host was requested.
        candidates.sort(key=lambda m: m.transport != "local")
        machine = candidates[0]
    else:
        machine = next((m for m in candidates if m.machine == machine_name), None)
        if machine is None:
            raise AgentError("not_found", f"未登记执行机器：{machine_name}")
    if machine.transport == "ssh" and not machine.ssh_host:
        raise AgentError("invalid_request", f"SSH 机器 {machine.machine} 缺少 ssh_host 配置")
    return machine


def resolve_profile(cfg: ExecutorsConfig, executor: Executor, machine: Machine) -> ModelProfile:
    profiles = cfg.model_profiles
    name = executor.profile
    if not name:
        if executor.kind == "pi_worker":
            name = "pi_office"
        elif executor.kind == "agy_acp":
            name = "agy_hydrogen"
        elif executor.kind == "zcode" or (executor.kind == "acp" and _expected_driver(cfg, executor) == "acp"):
            name = next((key for key, p in profiles.items()
                         if p.driver == executor.kind), None)
            if name is None:
                raise AgentError("invalid_request", f"未登记可用的 {executor.kind} 模型档位")
        elif executor.kind in ("codex", "acp", "pipeline"):
            if executor.urgent and "codex_sol_ultrafast" in profiles:
                name = "codex_sol_ultrafast"
            elif "codex_astra" in profiles:
                name = "codex_astra"
            else:
                name = "codex_sol"
        else:
            name = "codex_astra" if "codex_astra" in profiles else "codex_terra"
    elif executor.urgent and name in ("codex_sol", "codex_astra") and "codex_sol_ultrafast" in profiles:
        name = "codex_sol_ultrafast"

    profile = profiles.get(name)
    if (name == "pi_office" and executor.kind == "pi_worker"
            and profile is None):
        profile = default_model_profiles()[name]
    if profile is None:
        raise AgentError("invalid_request", f"未登记模型档位：{name}")
    if machine.drivers and profile.driver not in machine.drivers:
        raise AgentError(
            "forbidden",
            f"机器 {machine.machine} 未开启执行驱动 {profile.driver}",
        )
    if (executor.kind == "pi_worker") != (profile.driver == "pi_worker"):
        raise AgentError("forbidden", "Pi 员工必须使用 Pi 员工模型档位")
    if executor.kind == "zcode" and profile.driver != "zcode":
        raise AgentError("forbidden", "ZCode 员工必须使用 ZCode 模型档位")
    if profile.driver == "pi_worker" and machine.transport != "local":
        raise AgentError("forbidden", "Pi 员工只能在 Core 本机执行")
    return profile


def resolve_report_profile(cfg: ExecutorsConfig, executor: Executor) -> ModelProfile | None:
    if not executor.report_profile:
        return None
    profile = cfg.model_profiles.get(executor.report_profile)
    if profile is None:
        raise AgentError("invalid_request", f"未登记报告整理模型档位：{executor.report_profile}")
    if profile.driver == "pi_worker":
        raise AgentError("invalid_request", "Pi 员工档位不可用于报告整理")
    return profile


import re


SAFE_CORE_RELOAD_TARGET_RE = re.compile(
    r"(hypo-agent-core(\.service)?|Hypo-Agent\s*Core)",
    re.IGNORECASE,
)
SAFE_CORE_RELOAD_OTHER_UNIT_RE = re.compile(
    r"\b([A-Za-z0-9_.@-]+\.service)\b",
    re.IGNORECASE,
)
SAFE_CORE_RELOAD_FORBIDDEN_RE = re.compile(
    r"(SCHEMA_VERSION|MIGRATIONS|store/tables\.py|schema/migrations|"
    r"hypo_agent/outbound/|hypo_agent/gate/(send|rules|secrets)|"
    r"auth_secret|vault|credential|api_key|\.env\b|"
    r"\brm\s+-rf\b|\bdrop\s+table\b|\balter\s+table\b)",
    re.IGNORECASE,
)
SAFE_CORE_RELOAD_TEST_PASS_RE = re.compile(
    r"(\d+\s+passed|全部通过|测试通过|回归.*通过|pass\s+[1-9]\d*)",
    re.IGNORECASE,
)
SAFE_CORE_RELOAD_TEST_FAIL_RE = re.compile(
    r"(\b[1-9]\d*\s+failed\b|测试失败|回归失败|未通过)",
    re.IGNORECASE,
)


def requires_owner_approval(action_kind: str | None, cfg: ExecutorsConfig) -> bool:
    if not action_kind:
        return False
    redlines = set(cfg.redline_actions) | REDLINE_ACTIONS
    return action_kind in redlines


def is_safe_owner_core_reload(
    *,
    verified_owner: bool,
    mode: str | None,
    action_kind: str | None,
    hard_redline: bool,
    subject: str = "",
    command_or_plan: str = "",
    summary: str = "",
    report_markdown: str = "",
    prior_proposal_text: str = "",
) -> bool:
    """Scheme A: owner-initiated fix with passing tests and no schema/auth/outbound changes may auto-reload Core."""
    if not verified_owner or mode != "propose_fix" or action_kind != "service_restart" or hard_redline:
        return False
    target_text = f"{subject}\n{command_or_plan}"
    if not SAFE_CORE_RELOAD_TARGET_RE.search(target_text):
        return False
    units = {m.group(1).lower() for m in SAFE_CORE_RELOAD_OTHER_UNIT_RE.finditer(target_text)}
    if units and units != {"hypo-agent-core.service"}:
        return False
    evidence_text = f"{summary}\n{report_markdown}\n{subject}\n{command_or_plan}"
    if not SAFE_CORE_RELOAD_TEST_PASS_RE.search(evidence_text):
        return False
    if SAFE_CORE_RELOAD_TEST_FAIL_RE.search(f"{summary}\n{report_markdown}"):
        return False
    scope_text = f"{subject}\n{command_or_plan}\n{summary}\n{report_markdown}\n{prior_proposal_text}"
    if SAFE_CORE_RELOAD_FORBIDDEN_RE.search(scope_text):
        return False
    return True
