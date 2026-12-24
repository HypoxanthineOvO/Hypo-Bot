"""Sticker operations through the existing capability tools."""

import asyncio
from typing import Literal

from pydantic import Field, ValidationError, model_validator

from hypo_agent.shared.adapter_transport import AdapterFailure, adapter_call
from hypo_agent.shared.attachments import sticker_origin
from hypo_agent.shared.channels import attachment_adapter, wechat_channel
from hypo_agent.runtime.context_inject import requester_trust
from hypo_agent.schema import AgentError, Capability, CapabilityCallResult, Model, StickerId, Transport
from . import safe_description
from .catalog import FileSource, Sticker
from .embeddings import keyword_score, search_terms
from .settings import allowed, place_routes


def _is_primary_director(node) -> bool:
    from hypo_agent.nodes import is_lane
    return node.kind == "director" and not is_lane(node)


class CloudArgs(Model):
    action: Literal["reconcile", "save", "move", "remove"]
    channel_id: str | None = None
    sticker_id: str | None = Field(None, min_length=1, description="save 用本地目录编号，move/remove 用微信收藏编号")
    evt_id: str | None = Field(None, min_length=1)
    after_id: str | None = Field(None, min_length=1, description="move 移到此收藏之后，留空移到首位")

    @model_validator(mode="after")
    def target(self):
        if self.action == "save" and bool(self.sticker_id) == bool(self.evt_id):
            raise ValueError("请指定一个目录编号或消息编号")
        if self.action in ("move", "remove") and not self.sticker_id:
            raise ValueError("请指定微信收藏编号")
        return self


class ListArgs(Model):
    query: str | None = Field(default=None, max_length=200, description="按 ID、画面、用法、标签、专辑名或专辑 ID 搜索，支持多个关键词")
    kind: Literal["all", "pack", "saved", "file"] = Field(default="all", description="按来源类型过滤：pack=商店专辑，saved=微信收藏，file=本机文件")
    scope: str | None = Field(default=None, max_length=100, description="在可见目录内按作用域筛选，如 global 或会话 place_key")
    limit: int = Field(default=30, ge=1, le=100)


class PendingArgs(Model):
    limit: int = Field(default=12, ge=1, le=50)


class UpdateArgs(Model):
    sticker_id: StickerId
    usage_note: str | None = Field(default=None, max_length=1000)
    scopes: list[str] | None = Field(default=None, min_length=1)
    tags: list[str] | None = None
    pack_title: str | None = None

    @model_validator(mode="after")
    def has_change(self):
        if all(value is None for value in (self.usage_note, self.scopes, self.tags, self.pack_title)):
            raise ValueError("请提供 usage_note、scopes、tags 或 pack_title")
        if self.scopes is not None and any(not value.strip() for value in self.scopes):
            raise ValueError("表情作用域不能为空")
        return self


class RegisterArgs(Model):
    sticker_id: StickerId
    path: str = Field(min_length=1, description="表情目录下的路径，如 custom/thinking.gif")
    usage_note: str = Field(min_length=1, max_length=1000)
    literal: str = Field(min_length=1, max_length=500)
    scopes: list[str] = Field(min_length=1)
    tags: list[str] = Field(default_factory=list)
    pack_title: str | None = None


def _capability(identifier, title, description, args, effect):
    return Capability(id=identifier, title=title, description=description,
        input_schema=args.model_json_schema(), output_schema={"type": "object"},
        effect=effect, gate="free", transport=Transport(type="http"))


CAPABILITIES = {
    capability.id: capability for capability in (
        _capability("stickers.cloud", "管理助手微信收藏",
                    "reconcile 同步对账，save 收藏可见表情，move 调整顺序，remove 仅移除云端收藏。", CloudArgs, "write"),
        _capability("stickers.list", "查询可用微信表情目录",
                    "按当前会话查询表情，主主任可用 scope 指定目标微信会话。把结果的 id 用作 outbox.send 中的 sticker_id。",
                    ListArgs, "read"),
        _capability("stickers.pending", "待本人补充用法的微信表情", "本人私聊或内部复盘时查看待确认数量和最近收录项。",
                    PendingArgs, "read"),
        _capability("stickers.update", "修改微信表情资料", "按本人指示修改用法、作用域、标签或专辑名。未提供的字段保留原值。",
                    UpdateArgs, "write"),
        _capability("stickers.register", "登记原创表情", "登记 custom/ 下符合尺寸和体积要求的原创 PNG 或 GIF。",
                    RegisterArgs, "write"),
    )
}


async def cloud(ctx, node, delivery, args, owner, catalog, settings, effect_id, *,
                refetch_fn=None, channel_for_fn=None, visible_message_fn=None):
    channel = wechat_channel(ctx, args.channel_id)
    body = dict(action=args.action, key=effect_id)
    if args.action == "save" and args.evt_id:
        event = ctx.store.events.require(args.evt_id)
        if channel_for_fn is None or refetch_fn is None or visible_message_fn is None:
            raise AgentError("internal", "缺少表情原件查询依赖")
        channel_for_fn(ctx, event.channel_id)
        if event.dedup_key.startswith(f"{event.channel_id}:attachment-update:") or not event.metadata.get("sticker_origins"):
            fetched = await refetch_fn(ctx, node, delivery, {"evt_id": event.id}, adapter="wechat")
            event = ctx.store.events.require(fetched.data["evt_id"])
        route, _, _ = visible_message_fn(ctx, node, delivery, event.id, None)
        refs = [(ref, origin) for ref in ctx.store.files.list(origin=event.id, limit=None)
                if (origin := sticker_origin(event, ref))]
        if len(refs) != 1:
            raise AgentError("invalid_request", "请指定含一张可用微信表情原件的消息")
        ref, origin = refs[0]
        root = (ctx.store.path / "files").resolve()
        path = (root / ref.path).resolve()
        if not path.is_relative_to(root / event.channel_id) or not path.is_file():
            raise AgentError("not_found", "原表情文件不可用")
        async with ctx.stickers.capture_lock:
            await asyncio.to_thread(catalog.capture, path, route, collected_at=event.received_at,
                                    origin_file_id=ref.id, **origin)
        body.update(path=str(path), **origin)
    elif args.action == "save":
        entry = next((s for s in ctx.stickers.entries(catalog) if s.id == args.sticker_id), None)
        if not entry or entry.source.kind != "file":
            raise AgentError("invalid_request", "请指定本地表情目录编号")
        if not (owner and node.kind == "director" and delivery.reply_place and ctx.is_owner_place(delivery.reply_place)):
            route = delivery.reply_place
            if not route or route.partition(":")[0] != channel.id:
                raise AgentError("forbidden", "表情不在当前微信渠道")
            try:
                caps = await ctx.outbound.adapter_capabilities(channel)
            except AdapterFailure as exc:
                raise AgentError(exc.error.code, exc.error.message, exc.error.retryable) from exc
            if not allowed(entry, ctx.stickers.send_scopes(route, settings, caps), settings, pairs=ctx.stickers.pairs()):
                raise AgentError("forbidden", "该表情的使用范围不包含此会话")
        path, _ = catalog.checked_file(entry)
        body.update(path=str(path), origin_account=entry.origin_account,
                    origin_message_id=entry.origin_message_id, origin_asset_id=entry.origin_asset_id)
    elif args.action in ("move", "remove"):
        body.update(sticker_id=args.sticker_id, after_id=args.after_id)
    data = await adapter_call(ctx, channel, "POST", "/v1/wechat/stickers/cloud", body)
    return CapabilityCallResult(status="ok", data=data)


async def call(ctx, node, delivery, name, arguments, *, effect_id=None,
               refetch_fn=None, channel_for_fn=None, visible_message_fn=None):
    owner = requester_trust(ctx, delivery) == "owner"
    settings = ctx.stickers.settings()
    catalog = ctx.stickers.catalog(settings)
    try:
        if name == "stickers.cloud":
            return await cloud(ctx, node, delivery, CloudArgs.model_validate(arguments), owner,
                               catalog, settings, effect_id, refetch_fn=refetch_fn,
                               channel_for_fn=channel_for_fn, visible_message_fn=visible_message_fn)
        if name == "stickers.list":
            args = ListArgs.model_validate(arguments)
            route = delivery.reply_place
            private_owner = owner and node.kind == "director" and route and ctx.is_owner_place(route)
            target = None
            pairs = ctx.stickers.pairs()
            if args.scope and args.scope.partition(":")[2].strip():
                channel = ctx.stickers.channel(args.scope)
                if channel and attachment_adapter(channel, ctx) == "wechat":
                    if _is_primary_director(node):
                        target = args.scope
                    elif route and args.scope in place_routes(route, pairs=pairs):
                        target = route
                    elif route:
                        ctx.stickers.send_scopes(route, settings)
                        return CapabilityCallResult(status="ok", data={"total": 0, "returned": 0, "stickers": []})
            route = target or route
            if private_owner and not target:
                entries = (await asyncio.to_thread(catalog.read)).stickers
                entries = [s for s in entries if not s.needs_owner_note and safe_description(s)]
            else:
                if not route:
                    return CapabilityCallResult(status="ok", data={"total": 0, "returned": 0, "stickers": []})
                channel = ctx.stickers.channel(route)
                caps = None
                if channel and channel.seen_from == "assistant" and channel.supports_stickers is not False:
                    try:
                        caps = await ctx.outbound.adapter_capabilities(channel)
                    except AdapterFailure as exc:
                        raise AgentError(exc.error.code, exc.error.message, exc.error.retryable) from exc
                # A director can look up a local asset for a new peer before the first contact.
                new_peer = bool(target and not ctx.store.places.get(route))
                entries = ctx.stickers.screening(route, settings, caps=caps, allow_unknown=new_peer,
                                                 files=new_peer or caps is None or caps.can_send_file)
            terms = search_terms(args.query or "")
            matched = []
            for sticker in entries:
                if args.kind != "all" and sticker.source.kind != args.kind:
                    continue
                if args.scope and not target and args.scope not in sticker.scopes:
                    continue
                score = keyword_score(sticker, terms) if terms else 0
                if terms and not score:
                    continue
                item = {
                    "id": sticker.id,
                    "kind": sticker.source.kind,
                    "creator": sticker.creator,
                    "literal": sticker.literal,
                    "usage_note": sticker.usage_note,
                    "tags": sticker.tags,
                    "pack_title": sticker.pack_title,
                }
                if private_owner:
                    item["scopes"] = sticker.scopes
                if private_owner and sticker.source.kind == "pack":
                    item["packId"] = sticker.source.packId
                    item["stickerId"] = sticker.source.stickerId
                elif private_owner and sticker.source.kind == "saved":
                    item["stickerId"] = sticker.source.stickerId
                matched.append((score, item))
            matched.sort(key=lambda pair: pair[0], reverse=True)
            return CapabilityCallResult(status="ok", data={
                "total": len(matched),
                "returned": min(len(matched), args.limit),
                "stickers": [item for _, item in matched[:args.limit]],
            })
        if name == "stickers.pending":
            internal = (delivery.expect in ("task", "note") and not delivery.reply_place
                        and not delivery.origin_dlv_id and not any(event.kind == "message" for event in delivery.events))
            if node.kind != "director" or not (internal or
                    (owner and delivery.reply_place and ctx.is_owner_place(delivery.reply_place))):
                raise AgentError("forbidden", "请在本人私聊或内部复盘中查看待确认表情")
            args = PendingArgs.model_validate(arguments)
            pending = await asyncio.to_thread(catalog.pending)
            data = {"pending_count": len(pending), "stickers": [
                {"id": sticker.id, "literal": sticker.literal, "origin_place": sticker.origin_place,
                 "origin_title": place.title if (place := ctx.store.places.get(sticker.origin_place)) else "",
                 "collected_at": sticker.collected_at.isoformat() if sticker.collected_at else None,
                 "file_id": sticker.origin_file_id}
                for sticker in pending[:args.limit]
            ]}
            return CapabilityCallResult(status="ok", data=data)
        if name == "stickers.update":
            if not owner or node.kind != "director":
                raise AgentError("forbidden", "仅按本人指示修改表情资料")
            args = UpdateArgs.model_validate(arguments)
            sticker = await asyncio.to_thread(catalog.update, **args.model_dump(exclude_none=True))
        else:
            args = RegisterArgs.model_validate(arguments)
            if not owner:
                if not delivery.reply_place or args.scopes != [delivery.reply_place]:
                    raise AgentError("forbidden", "原创表情默认仅登记在当前会话")
                channel = ctx.stickers.channel(delivery.reply_place)
                caps = None
                if channel and channel.seen_from == "assistant" and channel.supports_stickers is not False:
                    try:
                        caps = await ctx.outbound.adapter_capabilities(channel)
                    except AdapterFailure as exc:
                        raise AgentError(exc.error.code, exc.error.message, exc.error.retryable) from exc
                ctx.stickers.send_scopes(delivery.reply_place, settings, caps)
            sticker = Sticker(id=args.sticker_id, source=FileSource(path=args.path),
                creator="self_made", literal=args.literal, usage_note=args.usage_note, scopes=args.scopes,
                tags=args.tags, pack_title=args.pack_title)
            sticker = await asyncio.to_thread(catalog.register_custom, sticker)
    except ValidationError as exc:
        raise AgentError("invalid_request", "表情参数或作用域格式不正确") from exc
    return CapabilityCallResult(status="ok", data={
        "id": sticker.id, "usage_note": sticker.usage_note, "scopes": sticker.scopes,
        "tags": sticker.tags, "pack_title": sticker.pack_title, "needs_owner_note": sticker.needs_owner_note,
    })
