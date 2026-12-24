"""Dynamic capability discovery and dispatch for ``channel_v1`` channels."""
from __future__ import annotations

from urllib.parse import quote

from hypo_agent.schema import AgentError, Capability, CapabilityCallResult, Transport
from hypo_agent.schema.channel_v1 import ChannelCapabilities
from hypo_agent.shared.adapter_transport import AdapterFailure, adapter_call, call
from hypo_agent.shared.channels import attachment_adapter
from . import attachments
from .contact_requests import is_primary_director

CONTACT_LIST_ID = "channel.contact_requests.list"
CONTACT_DECIDE_ID = "channel.contact_requests.decide"
ATTACH_FETCH_ID = "channel.attachment.fetch"
PRIMARY_ONLY = frozenset({CONTACT_LIST_ID, CONTACT_DECIDE_ID})

CONTACT_LIST_CAP = Capability(
    id=CONTACT_LIST_ID,
    title="查看联系人/入群申请",
    description="列出指定 channel_v1 助手渠道待处理的好友或入群申请。",
    input_schema={
        "type": "object",
        "additionalProperties": False,
        "properties": {"channel_id": {"type": "string", "minLength": 1, "maxLength": 128}},
    },
    output_schema={"type": "object"},
    effect="read",
    gate="free",
    transport=Transport(type="http"),
)

CONTACT_DECIDE_CAP = Capability(
    id=CONTACT_DECIDE_ID,
    title="审批联系人/入群申请",
    description="按 request_id 和 expected_version 同意、拒绝或忽略指定 channel_v1 助手渠道的申请。",
    input_schema={
        "type": "object",
        "additionalProperties": False,
        "required": ["request_id", "decision"],
        "properties": {
            "channel_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "request_id": {"type": "string", "minLength": 1, "maxLength": 256},
            "decision": {"type": "string", "enum": ["accept", "reject", "ignore"]},
            "expected_version": {"type": "string"},
            "reason": {"type": "string"},
        },
    },
    output_schema={"type": "object"},
    effect="act",
    gate="free",
    transport=Transport(type="http"),
)

ATTACH_FETCH_CAP = Capability(
    id=ATTACH_FETCH_ID,
    title="补拉通道附件",
    description="按 asset_id（及可选 channel_id、evt_id、variant=preview|original）从 channel_v1 通道补拉可见消息的附件并登记为 file_id。",
    input_schema={
        "type": "object",
        "additionalProperties": False,
        "required": ["asset_id"],
        "properties": {
            "channel_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "evt_id": {"type": "string", "minLength": 1, "maxLength": 512},
            "asset_id": {"type": "string", "minLength": 1, "maxLength": 256},
            "variant": {"type": "string", "enum": ["preview", "original"]},
        },
    },
    output_schema={"type": "object"},
    effect="read",
    transport=Transport(type="http"),
)

STATIC_IDS = frozenset({CONTACT_LIST_ID, CONTACT_DECIDE_ID, ATTACH_FETCH_ID})


def channels(ctx):
    return [
        c for c in ctx.config.current.channels.channels
        if c.enabled and c.kind == "real" and attachment_adapter(c, ctx) == "channel_v1"
    ]


def _pick_channel(ctx, channel_id: str | None = None, *, writable: bool = False):
    pool = [c for c in channels(ctx) if (not writable or c.seen_from == "assistant") and (channel_id is None or c.id == channel_id)]
    if len(pool) != 1:
        raise AgentError(
            "not_found" if not pool else "invalid_request",
            "没有可用的 channel_v1 渠道" if not pool else "有多个 channel_v1 渠道，请指定 channel_id",
        )
    return pool[0]


async def fetch_capabilities(ctx, channel) -> ChannelCapabilities | None:
    try:
        return await call(ctx, channel, "GET", "/v1/channel/capabilities", ChannelCapabilities, timeout_cap=2.0)
    except AdapterFailure:
        return None


async def list_capabilities(ctx, node=None) -> tuple[list[Capability], dict[str, tuple[object, str]]]:
    """Return dynamic capabilities for all enabled ``channel_v1`` channels."""
    caps_out: list[Capability] = []
    ext_index: dict[str, tuple[object, str]] = {}
    v1_channels = channels(ctx)
    if not v1_channels:
        return caps_out, ext_index
    primary = True if node is None else is_primary_director(node)
    caps_out.append(ATTACH_FETCH_CAP)
    has_manage = False
    seen_read: set[tuple[str, str]] = set()
    for channel in v1_channels:
        ch_caps = await fetch_capabilities(ctx, channel)
        if ch_caps is None:
            continue
        writable = channel.seen_from == "assistant" and not ch_caps.read_only
        if primary and writable and ch_caps.contacts.manage_requests:
            has_manage = True
        platform = channel.platform or attachment_adapter(channel, ctx) or channel.id
        for spec in ch_caps.extensions:
            is_write = spec.effect in ("write", "act")
            if is_write and (not writable or not primary):
                continue
            if not is_write:
                dedup_key = (platform, spec.name)
                if dedup_key in seen_read:
                    continue
                seen_read.add(dedup_key)
            ext_index[spec.name] = (channel, spec.effect)
            caps_out.append(
                Capability(
                    id=spec.name,
                    title=spec.name,
                    description=spec.description or f"{channel.id} 扩展动作 {spec.name}",
                    input_schema=spec.input_schema or {"type": "object"},
                    output_schema=spec.output_schema or {"type": "object"},
                    effect="write" if is_write else "read",
                    gate="free",
                    transport=Transport(type="http"),
                )
            )
    if has_manage:
        caps_out.extend((CONTACT_LIST_CAP, CONTACT_DECIDE_CAP))
    return caps_out, ext_index


async def resolve_extension(ctx, capability_id: str, channel_id: str | None = None):
    candidates = [c for c in channels(ctx) if channel_id is None or c.id == channel_id]
    fallback = None
    for channel in candidates:
        ch_caps = await fetch_capabilities(ctx, channel)
        if ch_caps is None:
            continue
        for spec in ch_caps.extensions:
            if spec.name != capability_id:
                continue
            if channel_id is not None:
                return channel, ch_caps, spec
            is_write = spec.effect in ("write", "act")
            writable = channel.seen_from == "assistant" and not ch_caps.read_only
            if not is_write or writable:
                return channel, ch_caps, spec
            if fallback is None:
                fallback = (channel, ch_caps, spec)
    return fallback if fallback is not None else (None, None, None)


def _find_asset_events(ctx, asset_id: str, *, channel_id: str | None = None, evt_id: str | None = None) -> list:
    if evt_id:
        event = ctx.store.events.get(evt_id)
        if event is None or (channel_id is not None and event.channel_id != channel_id):
            return []
        meta = event.metadata.get("channel_v1") or {}
        if asset_id in (meta.get("asset_ids") or ()) or meta.get("asset_id") == asset_id:
            return [event]
        return []
    rows = ctx.store.db.execute(
        "SELECT id FROM events WHERE json_extract(data, '$.metadata.channel_v1.asset_ids') LIKE ? "
        "OR json_extract(data, '$.metadata.channel_v1.asset_id') = ? ORDER BY rowid DESC",
        (f"%{asset_id}%", asset_id),
    ).fetchall()
    found = []
    seen = set()
    for (event_id,) in rows:
        event = ctx.store.events.get(event_id)
        if event is None or event.passive_system:
            continue
        if channel_id is not None and event.channel_id != channel_id:
            continue
        meta = event.metadata.get("channel_v1") or {}
        if asset_id in (meta.get("asset_ids") or ()) or meta.get("asset_id") == asset_id:
            if event.dedup_key.startswith(f"{event.channel_id}:attachment-update:") and event.reply_to:
                originals = ctx.store.events.list(dedup_key=f"{event.channel_id}:{event.reply_to}", limit=1)
                if originals:
                    event = originals[0]
            if event.id not in seen:
                seen.add(event.id)
                found.append(event)
    return found


def _find_asset_event(ctx, asset_id: str, *, channel_id: str | None = None, evt_id: str | None = None):
    matches = _find_asset_events(ctx, asset_id, channel_id=channel_id, evt_id=evt_id)
    return matches[0] if matches else None


async def _pick_contact_list_channel(ctx, channel_id: str | None = None):
    if channel_id is not None:
        return _pick_channel(ctx, channel_id, writable=False)
    candidates = channels(ctx)
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise AgentError("not_found", "没有可用的 channel_v1 渠道")
    preferred = []
    for channel in candidates:
        ch_caps = await fetch_capabilities(ctx, channel)
        if ch_caps is not None and (
            getattr(ch_caps.contacts, "read_requests", False) or ch_caps.contacts.manage_requests
        ):
            preferred.append(channel)
    if len(preferred) == 1:
        return preferred[0]
    return _pick_channel(ctx, None, writable=False)


async def run_static(ctx, node, delivery, capability_id: str, arguments: dict):
    channel_id = arguments.get("channel_id")
    if capability_id in PRIMARY_ONLY and not is_primary_director(node):
        raise AgentError("forbidden", "此能力仅限主主任使用")
    if capability_id == CONTACT_LIST_ID:
        channel = await _pick_contact_list_channel(ctx, channel_id)
        data = await adapter_call(ctx, channel, "GET", "/v1/channel/contact-requests")
        return CapabilityCallResult(status="ok", data={"channel_id": channel.id, **data})
    if capability_id == CONTACT_DECIDE_ID:
        channel = _pick_channel(ctx, channel_id, writable=True)
        request_id = arguments.get("request_id")
        decision = arguments.get("decision")
        if not request_id or decision not in ("accept", "reject", "ignore"):
            raise AgentError("invalid_request", "缺少 request_id 或无效的 decision")
        if ctx.gate.dry_run(dlv_id=delivery.id):
            return CapabilityCallResult(status="ok", data={"dry_run": True, "channel_id": channel.id, "request_id": request_id, "decision": decision})
        body = {"decision": decision}
        if arguments.get("expected_version"):
            body["expected_version"] = arguments["expected_version"]
        if arguments.get("reason"):
            body["reason"] = arguments["reason"]
        data = await adapter_call(
            ctx,
            channel,
            "POST",
            f"/v1/channel/contact-requests/{quote(str(request_id), safe='')}/decision",
            body,
        )
        return CapabilityCallResult(status="ok", data={"channel_id": channel.id, **data})
    asset_id = arguments.get("asset_id")
    if not asset_id:
        raise AgentError("invalid_request", "缺少 asset_id")
    candidates = _find_asset_events(ctx, str(asset_id), channel_id=channel_id, evt_id=arguments.get("evt_id"))
    if not candidates:
        raise AgentError("not_found", "没有找到包含该附件的可见消息")
    event = None
    last_forbidden: AgentError | None = None
    for candidate in candidates:
        try:
            attachments.require_visible_event(ctx, node, delivery, candidate)
            event = candidate
            break
        except AgentError as exc:
            if exc.error.code == "forbidden":
                last_forbidden = exc
                continue
            raise
    if event is None:
        raise last_forbidden or AgentError("forbidden", "只能读取本节点可见的消息附件")
    if ctx.store.events.list(dedup_key=event.dedup_key + ":recall", limit=1):
        raise AgentError("not_found", "该附件所在的消息已撤回")
    channel = _pick_channel(ctx, event.channel_id, writable=False)
    variant = arguments.get("variant") or "original"
    result = await attachments.fetch_channel_v1_batch(ctx, channel, event.id, str(asset_id), variant=variant)
    return CapabilityCallResult(
        status="ok",
        data={"channel_id": channel.id, "asset_id": str(asset_id), "variant": variant, **result.data},
        labels=result.labels,
    )


async def run_extension(ctx, node, delivery, channel, ch_caps: ChannelCapabilities, spec, arguments: dict):
    is_write = spec.effect in ("write", "act")
    if is_write and not is_primary_director(node):
        raise AgentError("forbidden", f"扩展写动作 {spec.name} 仅限主主任使用")
    if is_write and (channel.seen_from != "assistant" or ch_caps.read_only):
        raise AgentError("forbidden", f"只读渠道禁止执行扩展写动作 {spec.name}")
    if is_write and ctx.gate.dry_run(dlv_id=delivery.id):
        return CapabilityCallResult(status="ok", data={"dry_run": True, "channel_id": channel.id, "action": spec.name})
    forwarded = dict(arguments or {})
    props = (spec.input_schema or {}).get("properties") or {}
    if "channel_id" not in props:
        forwarded.pop("channel_id", None)
    data = await adapter_call(
        ctx,
        channel,
        "POST",
        f"/v1/channel/actions/{quote(spec.name, safe='.')}",
        {"args": forwarded, "wait_ms": 3000},
    )
    return CapabilityCallResult(status="ok", data={"channel_id": channel.id, **data})
