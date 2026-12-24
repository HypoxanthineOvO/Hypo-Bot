"""Platform-agnostic channel lookup and adapter classification helpers (Layer 0)."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from hypo_agent.schema import AgentError, effective_speak_policy

LEGACY_ADAPTER_KINDS = ("qqbot", "qq", "wechat", "telegram", "sim")


def attachment_adapter(channel, ctx=None, *, adapters=None) -> str | None:
    """Resolve the adapter kind for a channel without guessing when declared explicitly."""
    if channel is None:
        return None
    explicit_kind = getattr(channel, "adapter_kind", None)
    if explicit_kind:
        return explicit_kind
    explicit_platform = getattr(channel, "platform", None)
    if explicit_platform:
        return explicit_platform

    # Legacy fallback for older configs without explicit adapter_kind / platform.
    endpoint = urlsplit(channel.endpoint)
    adapters = ctx.config.current.adapters if ctx and endpoint.port else adapters
    if adapters and endpoint.port:
        matches = [
            name for name in ("qqbot", "qq", "wechat")
            if getattr(adapters, name).port == endpoint.port
        ]
        if len(matches) == 1:
            return matches[0]
    for name in (endpoint.path.rstrip("/").rsplit("/", 1)[-1], channel.id):
        parts = re.split(r"[-_.]", name.casefold())
        if "qqbot" in parts or ("qq" in parts and "bot" in parts):
            return "qqbot"
        if "wechat" in parts:
            return "wechat"
        if "qq" in parts:
            return "qq"
    return None


def is_qqbot_channel(channel, caps=None) -> bool:
    """Explicitly identify official QQ Bot channels without sniffing can_send_sticker."""
    if getattr(channel, "adapter_kind", None) == "qqbot":
        return True
    if caps is not None and getattr(caps, "adapter_kind", None) == "qqbot":
        return True
    return False


def channel_for_id(ctx, channel_id: str):
    return next(
        (channel for channel in ctx.config.current.channels.channels
         if channel.id == channel_id and channel.enabled),
        None,
    )


def wechat_channel(ctx, channel_id: str | None = None):
    channels = [
        channel for channel in ctx.config.current.channels.channels
        if channel.enabled and channel.kind == "real" and channel.seen_from == "assistant"
        and attachment_adapter(channel, ctx) == "wechat"
        and (channel_id is None or channel.id == channel_id)
    ]
    if len(channels) != 1:
        raise AgentError(
            "not_found" if not channels else "invalid_request",
            "没有可用的助手微信渠道" if not channels else "有多个助手微信渠道，请指定 channel_id",
        )
    return channels[0]


def sendable(ctx, place_key: str) -> bool:
    channel_id = place_key.split(":", 1)[0]
    place = ctx.store.places.get(place_key)
    if effective_speak_policy(place) == "silent":
        return False
    if channel_id == "console":
        return place_key == "console:owner"
    channel = channel_for_id(ctx, channel_id)
    return bool(channel and channel.seen_from == "assistant")
