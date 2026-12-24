"""Loopback boundary shared by sealed evaluation transports."""
import os
from pathlib import Path
from urllib.parse import urlsplit

SEAL_PORT = "HYPO_EGRESS_SEAL_PORT"
ALLOW_AGY_ACP_ENV = "HYPO_EGRESS_ALLOW_AGY_ACP"


def _uses_agy_acp(runtime):
    models = (*runtime.models.values(), runtime.pi_fallback_model, *runtime.pi_fallback_models)
    return bool(runtime.pi_agy_binary) or any(
        isinstance(model, str) and model.startswith("agy-acp/") for model in models
    )


def is_sim_endpoint(endpoint, port):
    try:
        url = urlsplit(endpoint)
        return (1 <= port <= 65535 and url.scheme == "http" and url.netloc == f"127.0.0.1:{port}"
                and not url.query and not url.fragment and url.port == port)
    except (TypeError, ValueError):
        return False


def enforce_egress_seal(endpoint):
    value = os.environ.get(SEAL_PORT)
    if value is None:
        return
    try:
        port = int(value)
    except ValueError:
        port = 0
    if not is_sim_endpoint(endpoint, port):
        raise EgressSealError("L2 出口熔断拦截")


class EgressSealError(ValueError):
    pass


def assert_l2_egress_sealed(snapshot, sim_port, run_dir, *, allow_agy_acp=None):
    if allow_agy_acp is None:
        allow_agy_acp = os.environ.get(ALLOW_AGY_ACP_ENV) == "1"
    runtime, adapters = snapshot.runtime, snapshot.adapters
    blocked = []
    if (not 1 <= sim_port <= 65535 or any(channel.enabled and (channel.kind != "simulated"
                                 or not is_sim_endpoint(channel.endpoint, sim_port)
                                 or urlsplit(channel.endpoint).path != f"/{channel.id}")
            for channel in snapshot.channels.channels)
            or any(getattr(adapters, name).enabled for name in ("wechat", "qq", "qqbot"))
            or not adapters.sim.enabled or adapters.sim.port != sim_port):
        blocked.append("聊天渠道")
    voice = snapshot.notify.voice_bypass
    if voice and voice.enabled:
        blocked.append("语音旁路")
    if snapshot.features.comms:
        blocked.append("Comms Webhook")
    if any(cap.transport.type != "fixture" for cap in snapshot.capabilities.capabilities):
        blocked.append("外部能力")
    executors = snapshot.executors
    if (executors.machines or executors.vault_provider != "none" or runtime.acp_providers
            or runtime.pi_office_commands_file or (not allow_agy_acp and _uses_agy_acp(runtime))):
        blocked.append("Worker / ACP")
    if snapshot.transcribe.endpoint:
        blocked.append("语音转写")
    if snapshot.schedule.items:
        blocked.append("定时任务")
    proactive = getattr(snapshot, "proactive", None)
    root = Path(run_dir).resolve()
    if proactive is not None:
        tasks = (
            proactive.pulse,
            proactive.mp_radar,
            proactive.x_radar,
            proactive.family_care,
            proactive.idle_scheduler,
        )
        if any(task.enabled for task in tasks) or proactive.idle_scheduler.active_audit.enabled:
            blocked.append("主动任务")
        for task in tasks:
            db_path = getattr(task, "state_db_path", None)
            if db_path is not None:
                resolved_db = Path(os.path.expanduser(str(db_path))).resolve()
                if not resolved_db.is_relative_to(root):
                    blocked.append("主动任务状态库")
                    break
            core_db = getattr(task, "core_db_path", None)
            if core_db is not None:
                resolved_core = Path(os.path.expanduser(str(core_db))).resolve()
                if not resolved_core.is_relative_to(root):
                    blocked.append("主动任务核心库")
                    break
    sessions = Path(runtime.pi_sessions_dir or ".").resolve()
    if (runtime.endpoint or runtime.pi_endpoint or not sessions.is_relative_to(root)
            or sessions == root or not runtime.pi_socket or Path(runtime.pi_socket).resolve() != sessions / "host.sock"
            or (runtime.backend == "pi" and not runtime.pi_auto_start)):
        blocked.append("Pi Host")
    if blocked:
        raise EgressSealError("L2 出口熔断拦截：" + "、".join(blocked))



def enforce_worker_seal():
    if SEAL_PORT in os.environ:
        raise EgressSealError("L2 出口熔断拦截：Worker")
