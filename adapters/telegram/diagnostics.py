"""Safe correlation fields shared by adapter requests and Bot API calls."""
from contextvars import ContextVar
from hashlib import sha256
import re
from time import monotonic


send_id = ContextVar("telegram_log_send_id", default="-")


def log_id(value):
    if not value:
        return "-"
    from hypo_agent.gate.secrets import detect_secrets
    if re.fullmatch(r"[\w.-]{1,128}", value) and not detect_secrets(value, include_shareable_keys=True):
        return value
    # Unstructured identifiers may contain free text, URL credentials or newlines.
    return "hash-" + sha256(value.encode("utf-8", "backslashreplace")).hexdigest()[:16]


def elapsed_ms(started):
    return round((monotonic() - started) * 1000)
