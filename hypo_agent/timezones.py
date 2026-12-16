"""Resolve the local display and scheduling timezone."""
from contextvars import ContextVar
from zoneinfo import ZoneInfo

DEFAULT_TIMEZONE = "Asia/Shanghai"
_runtime_timezone: ContextVar[str] = ContextVar("runtime_timezone", default=DEFAULT_TIMEZONE)


def get_timezone(name: str | None = None) -> ZoneInfo:
    return ZoneInfo(name if name is not None else _runtime_timezone.get())


def use_runtime_timezone(name: str) -> None:
    _runtime_timezone.set(name)
