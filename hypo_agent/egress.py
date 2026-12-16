"""Loopback boundary shared by sealed evaluation transports."""
import os
from pathlib import Path
from urllib.parse import urlsplit

SEAL_PORT = "HYPO_EGRESS_SEAL_PORT"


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


def assert_l2_egress_sealed(snapshot, sim_port, run_dir):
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
            or runtime.pi_office_commands_file):
        blocked.append("Worker / ACP")
    if snapshot.transcribe.endpoint:
        blocked.append("语音转写")
    root = Path(run_dir).resolve()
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
