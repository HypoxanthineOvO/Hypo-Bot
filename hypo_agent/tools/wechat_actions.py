"""微信原消息操作。事件按节点可见性解析，账号由适配器渠道绑定。"""
from typing import Literal
from urllib.parse import urlencode

from pydantic import Field, model_validator

from hypo_agent.shared.destinations import sendable
from hypo_agent.schema import AgentError, Capability, CapabilityCallResult, Model, Transport
from hypo_agent.store.labels import unique
from .attachments import ReFetchArgs, attachment_adapter
from .contact_requests import adapter_call, wechat_channel
from .permissions import require_send_target
from .wechat_query import channel_for, require_place, segment, visible_message


class Article(ReFetchArgs):
    moment_id: str | None = Field(None, min_length=1)
    channel_id: str | None = Field(None, min_length=1)

    @model_validator(mode="after")
    def selector(self):
        if self.moment_id:
            if self.evt_id or self.account or self.message_id:
                raise ValueError("moment_id 不能与消息参数同时使用")
            return self
        if self.channel_id:
            raise ValueError("channel_id 仅用于 moment_id")
        return super().selector()


class Forward(Model):
    channel_id: str | None = None
    target: str = Field(min_length=1, description="微信目标会话 ID 或 channel_id:会话 ID")
    evt_ids: list[str] | None = Field(None, min_length=1)
    message_ids: list[str] | None = Field(None, min_length=1)
    mode: Literal["combine", "separate"] = "separate"
    title: str | None = None
    note: str | None = None

    @model_validator(mode="after")
    def references(self):
        if bool(self.evt_ids) == bool(self.message_ids):
            raise ValueError("请选择 evt_ids 或 message_ids")
        return self


class Recall(Model):
    channel_id: str | None = None
    evt_id: str | None = None
    message_id: str | None = None
    server_id: str | None = None

    @model_validator(mode="after")
    def references(self):
        if self.evt_id and not (self.message_id or self.server_id):
            return self
        if not self.evt_id and self.message_id and self.server_id:
            return self
        raise ValueError("请提供 evt_id 或 message_id 和 server_id")


TOOLS = {
    "wechat.article": (Article, "读取公众号文章", "按可见事件、账号和消息编号，或朋友圈 moment_id（可选 channel_id）读取文章 Markdown。", "read"),
    "wechat.forward": (Forward, "转发微信消息", "转发单条或多条消息，combine 合并，separate 逐条发送。", "write"),
    "wechat.recall": (Recall, "撤回微信消息", "撤回助手号已发送的消息，server_id 使用完整字符串。", "write"),
}
CAPABILITIES = {
    key: Capability(id=key, title=title, description=description, input_schema=model.model_json_schema(),
                    output_schema={"type": "object"}, effect=effect, gate="free", transport=Transport(type="http"))
    for key, (model, title, description, effect) in TOOLS.items()
}


async def run(ctx, node, delivery, key, arguments, effect_id):
    args = TOOLS[key][0].model_validate(arguments)
    forwarding = isinstance(args, Forward)
    reading = isinstance(args, Article)
    if reading and args.moment_id:
        channel = channel_for(ctx, args.channel_id) if args.channel_id else wechat_channel(ctx)
        path = f"/v1/wechat/moments/{segment(args.moment_id)}/article"
        return article_result(channel, await adapter_call(ctx, channel, "GET", path), [])
    refs = args.evt_ids if forwarding else ([args.evt_id] if args.evt_id else [])
    ids = []
    labels = []
    places = set()
    channel_id = getattr(args, "channel_id", None)
    for ref in refs or ():
        place, mid, source_labels = visible_message(ctx, node, delivery, ref, None)
        channel_id = channel_id or place.partition(":")[0]
        if not place.startswith(channel_id + ":"):
            raise AgentError("invalid_request", "原消息必须属于同一微信渠道")
        places.add(place)
        ids.append(mid)
        labels.extend(source_labels)
    if not ids:
        ids = args.message_ids if forwarding else [args.message_id]
        if node.kind != "director":
            place = delivery.reply_place
            current = require_place(ctx, node, delivery, place)
            if channel_id and current.id != channel_id:
                raise AgentError("forbidden", "渠道与当前会话不匹配")
            channel_id = current.id
            places.add(place)
        elif reading:
            # account 是上游账号，可能与渠道名不同。适配器在读取消息之前核对绑定。
            candidates = [c for c in ctx.config.current.channels.channels if c.enabled and c.kind == "real"
                          and attachment_adapter(c, ctx) == "wechat"]
            for candidate in candidates:
                try:
                    return await article(ctx, candidate, ids[0], args.account, None, labels)
                except AgentError as exc:
                    if exc.error.code != "not_found":
                        raise
            raise AgentError("not_found", "未找到此微信账号的文章")
    if not reading and not channel_id:
        assistants = [c.id for c in ctx.config.current.channels.channels if c.enabled and c.kind == "real"
                      and c.seen_from == "assistant" and attachment_adapter(c, ctx) == "wechat"]
        if len(assistants) == 1:
            channel_id = assistants[0]
    channel = channel_for(ctx, channel_id)
    conversation = next(iter(places)).partition(":")[2] if len(places) == 1 else None
    if reading:
        return await article(ctx, channel, ids[0], args.account, conversation, labels)
    if channel.seen_from != "assistant":
        raise AgentError("forbidden", "此微信账号只读")
    body = {"channel_id": channel.id, "idempotency_key": effect_id}
    if forwarding:
        target = args.target.removeprefix(channel.id + ":")
        destination = f"{channel.id}:{target}"
        require_send_target(node, destination)
        if not target.strip() or not sendable(ctx, destination):
            raise AgentError("forbidden", "该微信会话不可发送")
        body.update(target=target, message_ids=ids, source_thread_id=conversation,
                    mode=args.mode, title=args.title, note=args.note)
        path = "/v1/wechat/forwards"
    else:
        body.update(message_id=ids[0], server_id=args.server_id, conversation_id=conversation)
        path = "/v1/wechat/recall"
    if ctx.gate.dry_run(dlv_id=delivery.id):
        data = {"dry_run": True}
    else:
        data = await adapter_call(ctx, channel, "POST", path, body)
    return CapabilityCallResult(status="ok", data={**data, "channel_id": channel.id}, labels=unique(labels))


async def article(ctx, channel, message_id, account, conversation, labels):
    params = {"account": account} if account else {}
    if conversation:
        params["conversation_id"] = conversation
    path = f"/v1/wechat/messages/{segment(message_id)}/article"
    data = await adapter_call(ctx, channel, "GET", path + "?" + urlencode(params))
    return article_result(channel, data, labels)


def article_result(channel, data, labels):
    if not isinstance(data.get("markdown"), str):
        raise AgentError("unavailable", "微信未返回文章正文")
    return CapabilityCallResult(status="ok", labels=unique(labels), data={
        "channel_id": channel.id, "title": data.get("title"), "author": data.get("author"),
        "url": data.get("url"), "markdown": data["markdown"], "account_name": data.get("accountName"),
        "published_at": data.get("publishedAt")})
