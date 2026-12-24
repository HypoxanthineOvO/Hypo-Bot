"""微信和个人 QQ 共用的原库查询。账号由渠道绑定，查询结果不进入收件箱。"""
from urllib.parse import quote, urlencode

from pydantic import Field, model_validator

from hypo_agent.shared.adapter_transport import AdapterFailure
from hypo_agent.shared.channels import attachment_adapter, is_qqbot_channel
from hypo_agent.store.labels import unique
from hypo_agent.schema import AgentError, Capability, CapabilityCallResult, ContextMessagesArgs, Model, Transport
from hypo_agent.store.timeline import event_place
from .attachments import require_visible_event
from .contact_requests import adapter_call, is_primary_director
from .conversation import message_scope


class Page(Model):
    limit: int = Field(default=50, ge=1, le=200)
    cursor: str | None = Field(default=None, min_length=1)


class Scope(Model):
    place_key: str | None = Field(default=None, min_length=1, description="默认用当前场所")
    evt_id: str | None = Field(default=None, min_length=1, description="按可见事件定位场所或原消息")


class Members(Scope, Page):
    pass


class Messages(Scope, Page):
    query: str | None = None


class Search(Scope, Page):
    q: str = Field(min_length=1)


class Message(Scope):
    message_id: str | None = Field(default=None, min_length=1, description="原消息 id，与 evt_id 二选一")

    @model_validator(mode="after")
    def one_reference(self):
        if bool(self.evt_id) == bool(self.message_id):
            raise ValueError("提供 evt_id 或 message_id 其中一个")
        return self


class Context(Message):
    before: int = Field(default=5, ge=0, le=50)
    after: int = Field(default=5, ge=0, le=50)


class Directory(Page):
    channel_id: str | None = Field(default=None, min_length=1)
    query: str | None = None


class ResolveTarget(Model):
    channel_id: str | None = Field(default=None, min_length=1)
    name: str = Field(min_length=1)


QUERIES = {
    "wechat.messages": (Messages, "微信原库历史", "按可见会话查历史，query 可筛关键词。用 nextCursor 翻页。"),
    "wechat.search": (Search, "微信消息搜索", "用 q 搜索一个可见会话，留意返回的 searchScope 和 coverage。"),
    "wechat.message": (Message, "微信原消息", "按可见 evt_id 或会话中的 message_id 查原消息。"),
    "wechat.context": (Context, "微信消息前后文", "按 evt_id 或会话中的 message_id 查引用前后文。"),
    "wechat.members": (Members, "微信群成员", "查可见微信群的成员标识和备注。"),
    "wechat.contacts": (Directory, "微信联系人", "查账号联系人和备注。多个渠道请指定 channel_id。"),
    "wechat.conversations": (Directory, "微信会话", "查会话类型和可用未读数。多个渠道请指定 channel_id。"),
    "wechat.resolve_target": (ResolveTarget, "微信名称解析", "按名称查候选 ID。同名时请核实候选，不可猜测收件人。"),
}

def capabilities(queries):
    return {key: Capability(id=key, title=title, description=description, input_schema=model.model_json_schema(),
                            output_schema={"type": "object"}, effect="read", transport=Transport(type="http"))
            for key, (model, title, description) in queries.items()}


CAPABILITIES = capabilities(QUERIES)


def visible_to(node, key, queries=QUERIES):
    return issubclass(queries[key][0], Scope) or is_primary_director(node)


def channel_for(ctx, channel_id, adapter="wechat", *, include_simulated=False):
    channels = [c for c in ctx.config.current.channels.channels
                if c.enabled and (include_simulated or c.kind == "real")
                and (include_simulated and c.kind == "simulated" or attachment_adapter(c, ctx) == adapter)
                and (channel_id is None or c.id == channel_id)]
    if len(channels) != 1:
        raise AgentError("invalid_request" if channels else "not_found",
                         f"请指定唯一的 {adapter} channel_id" if channels else f"没有对应的 {adapter} 渠道")
    return channels[0]


def visible_message(ctx, node, delivery, evt_id, place_key):
    event = ctx.store.events.get(evt_id)
    if (not event or event.kind != "message" or not event_place(event) or event.passive_system
            or not event.dedup_key.startswith(f"{event.channel_id}:")):
        raise AgentError("not_found", "没有找到可引用的原消息")
    labels = list(require_visible_event(ctx, node, delivery, event))
    key = event_place(event)
    if place_key and key != place_key:
        raise AgentError("forbidden", "原消息必须与指定会话、账号一致")
    if ctx.store.events.list(dedup_key=event.dedup_key + ":recall", limit=1):
        raise AgentError("not_found", "原消息已撤回")
    message_id = event.dedup_key.partition(":")[2]
    if message_id.startswith("attachment-update:"):
        raise AgentError("invalid_request", "请指定原始消息，不能引用补收附件事件")
    return key, message_id, labels


def require_place(ctx, node, delivery, key, adapter="wechat", *, include_simulated=False):
    if not key or not key.partition(":")[2].strip():
        raise AgentError("invalid_request", "请指定 place_key 或可见的 evt_id")
    message_scope(ctx, node, delivery, ContextMessagesArgs(place_key=key))
    if node.kind != "director" and ctx.config.current.gate.enforce_label_levels and ctx.is_owner_place(key):
        raise AgentError("forbidden", "本人私聊仅可按已送达的单条事件查询")
    return channel_for(ctx, key.partition(":")[0], adapter, include_simulated=include_simulated)


def segment(value):
    if value in ("", ".", "..") or "/" in value or "\\" in value:
        raise AgentError("invalid_request", "会话或消息标识无效")
    return quote(value, safe="")


async def run(ctx, node, delivery, key, arguments):
    return await run_query(ctx, node, delivery, key, arguments, QUERIES)


async def run_query(ctx, node, delivery, key, arguments, queries):
    adapter, _, resource = key.partition(".")
    model = queries[key][0]
    if not visible_to(node, key, queries):
        raise AgentError("forbidden", "仅主主任可查询整个账号的名录")
    args = model.model_validate(arguments)
    params = args.model_dump(exclude_none=True, exclude={"place_key", "evt_id", "message_id", "channel_id"})
    labels = []
    if isinstance(args, Scope):
        place = args.place_key
        message_id = None
        if args.evt_id:
            place, message_id, labels = visible_message(ctx, node, delivery, args.evt_id, place)
        place = place or delivery.reply_place
        # 单条事件的可见性不能授权查看整段会话。
        if args.evt_id and resource == "message":
            channel = channel_for(ctx, place.partition(":")[0], adapter)
        else:
            channel = require_place(ctx, node, delivery, place, adapter)
        conversation = place.partition(":")[2]
        if resource == "members":
            if not (conversation.startswith("group:") if adapter == "qq" else conversation.endswith("@chatroom")):
                raise AgentError("invalid_request", "请指定群聊")
            resource = f"conversations/{segment(conversation)}/members"
        else:
            params["conversationId"] = conversation
            if isinstance(args, Message):
                resource = "messages/" + segment(message_id or args.message_id)
                if isinstance(args, Context):
                    resource += "/context"
    else:
        channel = channel_for(ctx, args.channel_id, adapter)
    if isinstance(args, ResolveTarget):
        data = await adapter_call(ctx, channel, "POST", f"/v1/{adapter}/resolve-target", params)
    else:
        data = await adapter_call(ctx, channel, "GET", f"/v1/{adapter}/{resource}?" + urlencode(params))
    if isinstance(args, Scope) and not isinstance(args, Members):
        rows = [data] if key == f"{adapter}.message" else data["items"]
        for row in rows:
            if row.get("conversationId") != conversation or not row.get("id"):
                raise AgentError("forbidden", "返回了指定会话之外的消息")
            dedup_key = f"{channel.id}:{row['id']}"
            for event in ctx.store.events.list(dedup_key=dedup_key, limit=1):
                if event_place(event) != place:
                    raise AgentError("forbidden", "原消息编号已登记在其他会话中")
                labels.extend(require_visible_event(ctx, node, delivery, event))
    return CapabilityCallResult(status="ok", data={**data, "channel_id": channel.id}, labels=unique(labels))


async def prepare_send(ctx, node, delivery, args, adapter="wechat", *, include_simulated=False):
    place = getattr(args.target, "place", None)
    if not place:
        raise AgentError("invalid_request", "引用或 @ 必须指定 target.place")
    channel = require_place(ctx, node, delivery, place, adapter, include_simulated=include_simulated)
    if channel.seen_from != "assistant":
        raise AgentError("forbidden", "该账号只读")
    if adapter == "qq" and channel.kind != "simulated":
        try:
            caps = await ctx.outbound.adapter_capabilities(channel)
        except AdapterFailure as exc:
            raise AgentError(exc.error.code, exc.error.message, exc.error.retryable) from exc
        if caps.read_only or not caps.can_send:
            raise AgentError("forbidden", "该 QQ 渠道只读")
        if is_qqbot_channel(channel, caps):
            adapter = "qqbot"
    if channel.kind != "simulated" and adapter not in ("wechat", "qqbot", "qq", "channel_v1"):
        raise AgentError("invalid_request", "该渠道不支持引用或 @")
    if args.mentions:
        card = ctx.store.places.get(place)
        if adapter == "qqbot" or adapter == "channel_v1" or channel.kind == "simulated":
            group = bool(
                (card and card.kind == "group")
                or place.endswith("@chatroom")
                or place.partition(":")[2].startswith("group:")
            )
        elif adapter == "qq":
            group = place.partition(":")[2].startswith("group:")
        else:
            group = place.endswith("@chatroom")
        if not group:
            raise AgentError("invalid_request", "只有群聊支持 @ 成员")
    reply = args.reply_to
    refs = args.source_refs
    labels = args.extra_labels
    message_id = reply if isinstance(reply, str) else getattr(reply, "messageId", None)
    if adapter in ("qq", "qqbot") and getattr(reply, "serverId", None):
        raise AgentError("invalid_request", "QQ 引用请使用同会话的 evt_id 或消息 ID")
    if message_id:
        if adapter == "qq":
            message_id = message_id.removeprefix("qq:").removeprefix("qq_owner:")
        evt_id = message_id if message_id.startswith("evt_") else None
        if not evt_id:
            known = ctx.store.events.list(dedup_key=f"{channel.id}:{message_id}", limit=1)
            evt_id = known[0].id if known else None
        if evt_id:
            _, original, source_labels = visible_message(ctx, node, delivery, evt_id, place)
            refs = list(dict.fromkeys([*refs, evt_id]))
            labels = unique([*labels, *source_labels])
            reply = original if isinstance(reply, str) else reply.model_copy(update={"messageId": original})
    content = list(args.content)
    for i, part in enumerate(content):
        if part.type == "text" and (part.text or "").strip():
            content[i] = part.model_copy(update={"reply_to": reply, "mentions": args.mentions})
            return args.model_copy(update={"content": content, "source_refs": refs, "extra_labels": labels})
    raise AgentError("invalid_request", "引用或 @ 需要一段非空文字")
