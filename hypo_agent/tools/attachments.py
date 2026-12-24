"""Node access to registered files and on-demand retrieval of visible channel attachments."""
from typing import Literal
from urllib.parse import quote, urlencode

from pydantic import Field, model_validator

from hypo_agent.core.conversation import context_message, has_never_labels
from hypo_agent.core.labels import event_labels, is_file_event, unique
from hypo_agent.inbox.attachments import AttachmentBatch
from hypo_agent.inbox.media import STICKER_ATTACHMENT
from hypo_agent.schema import (AdapterCapabilities, AgentError, ArchiveItem, ArchiveReadResult, Capability, CapabilityCallResult,
                               ContextMessagesArgs, Label, Model, Transport)
from hypo_agent.shared.adapter_transport import AdapterFailure, call
from hypo_agent.shared.attachments import register_content
from hypo_agent.shared.channels import attachment_adapter, is_qqbot_channel
from hypo_agent.store.timeline import event_place
from .conversation import message_scope
from .file_preview import preview
from .permissions import readable


class ReFetchArgs(Model):
    evt_id: str | None = Field(default=None, min_length=1, max_length=512)
    account: str | None = Field(default=None, min_length=1, max_length=128)
    message_id: str | None = Field(default=None, min_length=1, max_length=512)

    @model_validator(mode="after")
    def selector(self):
        if self.evt_id and not self.account and not self.message_id:
            return self
        if not self.evt_id and self.account and self.message_id:
            return self
        raise ValueError("请提供 evt_id 或同时提供 account 和 message_id")


class WeChatFetchArgs(ReFetchArgs):
    quality: Literal["best", "original", "standard", "normal", "encoded", "thumbnail"] | None = None


def refetch_capability(adapter, name, source):
    return Capability(id=f"{adapter}.attachment.fetch", title=f"补拉{name}附件",
        description=f"按 evt_id，或按 {source} 账号 account 和完整 message_id，"
                    f"查找核心中已收录的可见{name}消息并补拉图片、表情、文件、语音或视频附件。",
        input_schema={"type": "object", "additionalProperties": False, "oneOf": [
            {"required": ["evt_id"], "properties": {"account": False, "message_id": False}},
            {"required": ["account", "message_id"], "properties": {"evt_id": False}}],
            "properties": {key: {"type": "string", "minLength": 1, "maxLength": length} for key, length in
                           (("evt_id", 512), ("account", 128), ("message_id", 512))}},
        output_schema={"type": "object", "required": ["evt_id", "attachments"], "properties": {
            "evt_id": {"type": "string"}, "attachments": {"type": "array", "items": {"type": "object"}}}},
        effect="read", transport=Transport(type="http"))


WECHAT_REFETCH = refetch_capability("wechat", "微信", "Hypo-WeChat")
WECHAT_REFETCH.input_schema["properties"]["quality"] = WeChatFetchArgs.model_json_schema()["properties"]["quality"]
QQ_REFETCH = refetch_capability("qq", "QQ", "Hypo-QQ")
REFETCH_CAPABILITIES = {"wechat": WECHAT_REFETCH, "qq": QQ_REFETCH}


def require_visible_event(ctx, node, delivery, event):
    place = event_place(event)
    if not place:
        raise AgentError("not_found", "没有找到附件所在的消息")
    context = delivery.context
    paired = (node.kind == "chat" and delivery.reply_place in node.places
              and ctx.inbox.paired_owner_place(delivery.reply_place) == place and context
              and any(not message.redacted and (message.evt_id == event.id or event.id in message.source_refs)
                      for message in [*context.recent_messages, *context.later_messages,
                                      *([context.replied_message] if context.replied_message else [])]))
    if paired:
        allowed = {place}
    else:
        args = ContextMessagesArgs(place_key=place if node.kind == "chat" else None, evt_ids=[event.id])
        allowed, _ = message_scope(ctx, node, delivery, args)
    rows = ctx.store.search_timeline(place_key=place, allowed_places=allowed, evt_ids=[event.id],
                                     since=event.occurred_at, limit=1)
    if not rows or context_message(ctx.store, node, rows[0],
            enforce_labels=ctx.config.current.gate.enforce_label_levels).redacted:
        raise AgentError("forbidden", "只能读取本节点可见的消息附件")
    return rows[0].labels


def authorize_file_ref(ctx, node, delivery, ref):
    store = ctx.store
    origin = store.events.get(ref.origin)
    labels = ref.labels or [Label(info_class="unclassified")]
    if origin:
        labels = unique([*require_visible_event(ctx, node, delivery, origin), *labels])
    else:
        source = store.cap_calls.get(ref.origin) or store.deliveries.get(ref.origin)
        from_node = getattr(source, "from_node", getattr(source, "node_id", None))
        if from_node != node.id and (node.kind != "director" or (
                ctx.config.current.gate.enforce_label_levels and has_never_labels(store, labels))):
            raise AgentError("forbidden", "只能读取本节点可见的附件")
    item = ArchiveItem(id=ref.id, kind="file", labels=labels, data={},
                       source_refs=[origin.id] if origin else [])
    if not readable(ctx, node, delivery, item):
        raise AgentError("forbidden", "这份附件超过所在场所的可见等级")
    return item


async def read_registered(ctx, node, delivery, ref, *, original=False,
                          page_start=None, page_end=None, offset=None, limit=None):
    item = authorize_file_ref(ctx, node, delivery, ref)
    target_ref = ref
    original_fetch_failed = False
    if original and getattr(ref, "preview_only", False) and getattr(ref, "asset_id", None):
        origin = ctx.store.events.get(ref.origin)
        channel = next(
            (c for c in ctx.config.current.channels.channels
             if c.enabled and origin is not None and c.id == origin.channel_id),
            None,
        )
        if origin is not None and channel is not None and attachment_adapter(channel, ctx) == "channel_v1":
            try:
                query = urlencode({"asset_id": str(ref.asset_id), "variant": "original"})
                batch = await call(ctx, channel, "GET", f"/v1/channel/attachments?{query}", AttachmentBatch)
                fetched = register_batch(
                    ctx,
                    origin.id,
                    batch,
                    asset_id=str(ref.asset_id),
                    preview_only=False,
                )
                fid = next((entry.get("file_id") for entry in fetched.data.get("attachments", ()) if entry.get("file_id")), None)
                if fid:
                    target_ref = ctx.store.files.require(fid)
                    item.id = target_ref.id
                    item.labels = unique([*item.labels, *target_ref.labels])
                else:
                    original_fetch_failed = True
            except AdapterFailure:
                original_fetch_failed = True
        else:
            original_fetch_failed = True
    elif original and getattr(ref, "preview_only", False):
        original_fetch_failed = True
    item.data = await preview(
        ctx.store.path / "files", target_ref,
        original=original, original_fetch_failed=original_fetch_failed,
        page_start=page_start, page_end=page_end, offset=offset, limit=limit,
    )
    return ArchiveReadResult(item=item)


def attachment_events(store, args, channels):
    if args.evt_id:
        event = store.events.get(args.evt_id)
        return [event] if event else []
    return [event for channel_id in channels
            for event in store.events.list(dedup_key=f"{channel_id}:{args.message_id}", limit=1)]


def register_batch(ctx, event_id, batch, *, asset_id: str | None = None, preview_only: bool | None = None):
    store = ctx.store
    with store.transaction():
        event = store.events.require(event_id)
        old_labels = unique(event_labels(store, event))
        by_path = {ref.path: ref for ref in store.files.list(origin=event_id, limit=None)}
        items = []
        extra_meta = {}
        if asset_id is not None:
            extra_meta["asset_id"] = asset_id
        if preview_only is not None:
            extra_meta["preview_only"] = preview_only
        for result in batch.items:
            item = {"name": result.name, "status": result.status}
            if result.content and result.content.type in ("file", "image", "voice"):
                part = result.content
                ref = by_path.get(part.path)
                if ref is None:
                    try:
                        content, = register_content(
                            ctx, event.channel_id, event.id, [part],
                            file_meta=extra_meta or None,
                        )
                    except (AgentError, OSError, ValueError):
                        items.append({**item, "status": "storage_error"})
                        continue
                    ref = store.files.require(content.file_id)
                    if old_labels:
                        ref.labels = unique([*ref.labels, *old_labels])
                        store.files.put(ref)
                    by_path[ref.path] = ref
                if result.sticker_origin:
                    event.metadata.setdefault("sticker_origins", {})[ref.path] = result.sticker_origin.model_dump()
                    store.events.put(event)
                item.update(file_id=ref.id, name=ref.name, mime=ref.mime, size=ref.size)
            items.append(item)
        labels = unique([*old_labels, *(label for ref in by_path.values() for label in ref.labels)])
        return CapabilityCallResult(status="ok", data={"evt_id": event.id, "attachments": items}, labels=labels)


async def fetch_channel_v1_batch(ctx, channel, event_id: str, asset_id: str, variant: str = "original"):
    query = urlencode({"asset_id": str(asset_id), "variant": variant})
    try:
        batch = await call(ctx, channel, "GET", f"/v1/channel/attachments?{query}", AttachmentBatch)
    except AdapterFailure as exc:
        raise AgentError(exc.error.code, exc.error.message, exc.error.retryable) from None
    return register_batch(
        ctx,
        event_id,
        batch,
        asset_id=str(asset_id),
        preview_only=(variant == "preview"),
    )


async def refetch(ctx, node, delivery, arguments, *, adapter):
    args = (WeChatFetchArgs if adapter == "wechat" else ReFetchArgs).model_validate(arguments)
    channels = {channel.id: channel for channel in ctx.config.current.channels.channels if channel.enabled}
    for event in attachment_events(ctx.store, args, channels):
        channel = channels.get(event.channel_id)
        if (not channel or not event.dedup_key.startswith(channel.id + ":") or event.passive_system
                or (not args.evt_id and not is_file_event(event))):
            continue
        target = attachment_adapter(channel, ctx)
        if not args.evt_id and target != adapter:
            continue
        if target in ("wechat", "qq") and event.dedup_key.startswith(f"{channel.id}:attachment-update:"):
            if not event.reply_to:
                continue
            originals = ctx.store.events.list(dedup_key=f"{channel.id}:{event.reply_to}", limit=1)
            if (not originals or originals[0].channel_id != channel.id or originals[0].passive_system
                    or event_place(originals[0]) != event_place(event)):
                continue
            event = originals[0]
        try:
            require_visible_event(ctx, node, delivery, event)
        except AgentError as exc:
            if args.account and exc.error.code == "forbidden":
                continue
            raise
        if target not in REFETCH_CAPABILITIES:
            raise AgentError("invalid_request", "该渠道不支持补拉附件，请使用已收录的文件或请对方重发")
        if ctx.store.events.list(dedup_key=event.dedup_key + ":recall", limit=1):
            if args.evt_id:
                raise AgentError("not_found", "该附件所在的消息已撤回")
            continue
        message_id = event.dedup_key.removeprefix(channel.id + ":")
        params = {"message_id": message_id}
        if args.account:
            params["account"] = args.account
        try:
            if target == "qq":
                capabilities = await call(ctx, channel, "GET", "/v1/capabilities", AdapterCapabilities)
                if not capabilities.read_only and (
                    channel.seen_from == "owner"
                    or capabilities.supports_refetch is False
                    or is_qqbot_channel(channel, capabilities)
                ):
                    raise AgentError("invalid_request", "QQ Bot 不支持补拉附件，请使用已收录的文件或请对方重发")
            quality = getattr(args, "quality", None)
            batch = None
            if target != "wechat" or not quality:
                batch = await call(ctx, channel, "GET", f"/v1/{target}/attachments?" + urlencode(params), AttachmentBatch)
            if target == "wechat" and (quality or (batch.items and all(
                    item.status in ("not_found", "failed", "expired") for item in batch.items))):
                path = "/v1/wechat/messages/" + quote(message_id, safe="") + "/media-transfers"
                batch = await call(ctx, channel, "POST", path, AttachmentBatch,
                                   {"quality": quality or "best", "account": args.account})
        except AdapterFailure as exc:
            if exc.error.code == "not_found" and not args.evt_id:
                continue
            raise AgentError(exc.error.code, exc.error.message, exc.error.retryable) from None
        result = register_batch(ctx, event.id, batch)
        sticker_refs = [ctx.store.files.require(item["file_id"])
                        for item, attachment in zip(result.data["attachments"], batch.items)
                        if "file_id" in item and attachment.content.type == "image"
                        and attachment.content.text == STICKER_ATTACHMENT]
        if sticker_refs:
            await ctx.behavior.received(event, (ref.id for ref in sticker_refs))
        return result
    raise AgentError("not_found", "没有找到对应账号和消息编号的可见附件消息")
