from __future__ import annotations
from dataclasses import dataclass, field
from datetime import timedelta, timezone
from typing import TYPE_CHECKING
import asyncio
from ipaddress import ip_address
from urllib.parse import urlsplit
import httpx
from hypo_agent.schema import JournalEntry, Refs, new_id, now
from .ports import *


@dataclass
class Context:
    store: object
    config: object
    http: httpx.AsyncClient
    inbox: InboxPort = None
    outbound: OutboundPort = None
    switchboard: SwitchboardPort = None
    judge: JudgePort = None
    runtime: RuntimePort = None
    tools: ToolsPort = None
    nodes: NodesPort = None
    gate: GatePort = None
    archive: ArchivePort = None
    capability: CapabilityPort = None
    stickers: object = None
    behavior: object = None
    duty: DutyPort = None
    console: ConsolePort = None
    worker_manager: object = None
    clock_offset_s: float = 0
    modules: list = field(default_factory=list)
    core_handlers: dict[str, CoreEventHandler] = field(default_factory=dict)
    ask_hooks: list[AskHook] = field(default_factory=list)
    stopping: asyncio.Event = field(default_factory=asyncio.Event)
    shutdown_requested: asyncio.Event = field(default_factory=asyncio.Event)
    voice_waiters: dict[str, set[asyncio.Event]] = field(default_factory=dict, init=False, repr=False)
    loopback_http: httpx.AsyncClient | None = None
    loop_watchdog: object = None
    _default_http: httpx.AsyncClient = field(init=False, repr=False)

    def __post_init__(self):
        self._default_http = self.http

    def http_for(self, url, http_override=None, *, direct: bool = False):
        # An injected client takes over all routes, including loopback and direct requests.
        if http_override is not None and http_override is not self._default_http:
            return http_override
        if self.http is not self._default_http or self.loopback_http is None:
            return self.http
        if direct:
            return self.loopback_http
        host = urlsplit(url).hostname
        local = bool(host and host.rstrip(".") == "localhost")
        if host and not local:
            try:
                local = ip_address(host).is_loopback
            except ValueError:
                pass
        return self.loopback_http if local else self.http

    async def close_http(self):
        if self.loopback_http is not None:
            await self.loopback_http.aclose()
        if self.http is not self._default_http:
            await self._default_http.aclose()
        await self.http.aclose()

    def timezone(self):
        from hypo_agent.timezones import get_timezone
        return get_timezone(self.config.current.runtime.timezone)

    def now(self):
        current = now(self.config.current.runtime.timezone)
        if not self.clock_offset_s:
            return current
        return (current.astimezone(timezone.utc) + timedelta(seconds=self.clock_offset_s)).astimezone(current.tzinfo)

    def entry(self, trace_id, module, action, summary, *, outcome="ok", detail=None,
              refs=None, config_version=None, **kwargs):
        return JournalEntry(id=new_id("jr"), at=self.now(), trace_id=trace_id,
            module=module, action=action, summary=summary, outcome=outcome,
            detail=detail or {}, refs=Refs(**(refs or {})),
            config_version=config_version or self.config.version, **kwargs)

    def log(self, trace_id, module, action, summary, **kwargs):
        entry = self.entry(trace_id, module, action, summary, **kwargs)
        return self.store.journal.put(entry)

    def owner(self):
        owner = self.store.owner_person()
        if owner is None:
            raise StopIteration
        return owner

    def is_owner_place(self, place_key: str) -> bool:
        if place_key.startswith("console:") or place_key in self.config.current.gate.owner_private_places:
            return True
        channel_id = place_key.split(":", 1)[0]
        channel = next((c for c in self.config.current.channels.channels if c.id == channel_id), None)
        place = self.store.places.get(place_key)
        return bool(channel and channel.seen_from == "assistant" and place
                    and place.kind == "direct" and place.peer_person_id == self.owner().id)
