"""Session backends used by the delivery coordinator."""
from collections.abc import AsyncIterator
from typing import Protocol

from hypo_agent.fakes import FakeSessions
from hypo_agent.schema import Bootstrap, Delivery, NodeCard, SessionEvent

from .pi import PiSessions


class RuntimeBackend(Protocol):
    name: str
    implementation: str
    tools_via: str
    refresh_bootstrap: bool
    manages_node_tokens: bool

    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def ensure(self, node: NodeCard, bootstrap: Bootstrap) -> str: ...
    async def rebuild(self, node: NodeCard, bootstrap: Bootstrap) -> str: ...
    async def status(self, ref: str, *, health: bool = False) -> str: ...
    async def submit(self, ref: str, delivery: Delivery) -> None: ...
    async def has_delivery(self, ref: str, delivery_id: str) -> str: ...
    async def cancel(self, ref: str, delivery_id: str) -> str: ...
    def events(self, ref: str, after_seq: int) -> AsyncIterator[SessionEvent]: ...
    def set_mode(self, mode: str) -> None: ...


def _fake_sessions(ctx):
    return FakeSessions(ctx.config.current.runtime.fixtures_dir, ctx.store.path / "fake_sessions.json")


SESSION_BACKENDS = {"fake": _fake_sessions, "pi": PiSessions}


def create_backend(ctx) -> RuntimeBackend:
    return SESSION_BACKENDS[ctx.config.current.runtime.backend](ctx)
