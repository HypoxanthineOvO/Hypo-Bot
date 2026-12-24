"""Platform-agnostic typing indicator during direct replies; overlapping turns share state."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import logging
from time import monotonic
from urllib.parse import quote

from hypo_agent.shared.adapter_transport import AdapterReply, call
from hypo_agent.shared.channels import attachment_adapter

log = logging.getLogger(__name__)


def _destination(ctx, delivery):
    if delivery.expect != "reply" or not delivery.reply_place:
        return None
    channel_id, _, place = delivery.reply_place.partition(":")
    if not place:
        return None
    direct_event = next(
        (event for event in delivery.events
         if event.kind == "message" and not event.passive_system and not event.from_self
         and event.channel_id == channel_id and event.place and event.place.kind == "direct"
         and event.place.id == place),
        None,
    )
    if direct_event is None:
        return None
    channel = next(
        (c for c in ctx.config.current.channels.channels
         if c.enabled and c.kind == "real" and c.id == channel_id and c.seen_from == "assistant"),
        None,
    )
    if not channel or ctx.gate.dry_run(dlv_id=delivery.id):
        return None
    adapter = attachment_adapter(channel, ctx)
    if adapter == "wechat":
        return channel, place, "legacy_wechat"
    cached = getattr(getattr(ctx, "outbound", None), "_capabilities", {}).get((channel.id, channel.endpoint))
    caps = cached[1] if (cached is not None and cached[0] > monotonic()) else None
    if caps is not None and getattr(caps, "supports_typing", None) is True:
        return channel, place, "channel_v1"
    return None


def _schedule(runtime, destination, active):
    channel, place, mode = destination
    key = (channel.id, place)
    tasks = runtime.typing_tasks
    previous = tasks.get(key)

    async def update():
        try:
            if previous:
                await previous
            if mode == "legacy_wechat":
                await call(
                    runtime.ctx, channel, "PUT", "/v1/wechat/typing", AdapterReply,
                    {"channel_id": channel.id, "conversation_id": place, "active": active, "mode": "typing"},
                    timeout_cap=2.0,
                )
            else:
                account_id = getattr(channel, "self_account", channel.id)
                await call(
                    runtime.ctx, channel, "POST",
                    f"/v1/accounts/{quote(str(account_id), safe='')}/conversations/{quote(str(place), safe='')}/typing",
                    AdapterReply,
                    {"active": active, "mode": "typing", "wait_ms": 2000},
                    timeout_cap=2.0,
                )
        except Exception as exc:
            log.debug("输入状态更新失败 %s", type(exc).__name__)
        finally:
            if tasks.get(key) is asyncio.current_task():
                tasks.pop(key)

    tasks[key] = asyncio.create_task(update())


@contextmanager
def typing_turn(runtime, delivery):
    destination = None
    counts = None
    key = None
    try:
        destination = _destination(runtime.ctx, delivery)
        if destination:
            counts = runtime.typing_turns
            key = delivery.reply_place
            if key not in counts:
                _schedule(runtime, destination, True)
            counts[key] = counts.get(key, 0) + 1
    except Exception as exc:
        destination = None
        log.debug("输入状态启动失败 %s", type(exc).__name__)
    try:
        yield
    finally:
        if destination and counts is not None and key is not None:
            counts[key] -= 1
            if not counts[key]:
                del counts[key]
                _schedule(runtime, destination, False)
