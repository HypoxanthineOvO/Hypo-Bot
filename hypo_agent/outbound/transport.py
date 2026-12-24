"""Compatibility re-export; implementation lives in hypo_agent.shared.adapter_transport."""
from hypo_agent.shared.adapter_transport import (
    DEFINITE_SEND_ERRORS,
    AdapterFailure,
    AdapterReply,
    adapter_call,
    call,
    send_timeout_for,
)

__all__ = [
    "DEFINITE_SEND_ERRORS",
    "AdapterFailure",
    "AdapterReply",
    "adapter_call",
    "call",
    "send_timeout_for",
]
