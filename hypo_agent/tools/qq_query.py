"""QQ 原库查询、助手撤回与官方机器人状态查询。"""
from pydantic import BaseModel, ConfigDict, Field

from hypo_agent.schema import AgentError, Capability, CapabilityCallResult

from .contact_requests import adapter_call, is_primary_director
from . import wechat_query as shared


class _BotModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SendRef(_BotModel):
    snd_id: str = Field(min_length=1, max_length=128)


class BotStatus(_BotModel):
    channel_id: str | None = Field(default=None, min_length=1, max_length=64)
    place_key: str | None = Field(default=None, min_length=1, max_length=160)


QUERIES = {
    "qq.messages": (shared.Messages, "QQ 原库历史", "查可见会话，query 可筛选关键词。用 nextCursor 翻页。"),
    "qq.search": (shared.Search, "QQ 消息搜索", "用 q 搜索一个可见会话，注意 searchScope 和 coverage。"),
    "qq.message": (shared.Message, "QQ 原消息", "按可见 evt_id 或会话中的完整 message_id 查询。"),
    "qq.context": (shared.Context, "QQ 消息前后文", "按 evt_id 或完整 message_id 查同一会话前后文。"),
    "qq.members": (shared.Members, "QQ 群历史发言人", "查询当前可见群的历史发言人，可能缺少未发言成员。"),
    "qq.contacts": (shared.Directory, "QQ 联系人", "查联系人与备注。多个渠道请指定 channel_id。"),
    "qq.conversations": (shared.Directory, "QQ 会话", "查个人号会话。多个渠道请指定 channel_id。"),
    "qq.resolve_target": (shared.ResolveTarget, "QQ 名称解析", "按名称查候选 ID，重名时须核实。"),
}

BOT_TOOLS = {
    "qq.recall": (SendRef, "QQ 助手撤回消息", "按 snd_id 撤回助手小号发出的 QQ 消息。", "write"),
    "qqbot.recall": (SendRef, "QQ Bot 撤回消息", "2 分钟内按 snd_id 撤回机器人自己刚发的 QQ 消息。", "write"),
    "qqbot.send_detail": (SendRef, "QQ Bot 发送明细", "按 snd_id 查看 QQ Bot 逐段回执与发送进度。", "read"),
    "qqbot.status": (BotStatus, "QQ Bot 状态", "查询 QQ Bot 账号/网关状态，或指定可见群 place_key 查群内状态。", "read"),
}

CAPABILITIES = {
    **shared.capabilities(QUERIES),
    **{
        key: Capability(
            id=key, title=title, description=description,
            input_schema=model.model_json_schema(),
            output_schema={"type": "object"},
            effect=effect, gate="free", transport={"type": "fixture"},
        )
        for key, (model, title, description, effect) in BOT_TOOLS.items()
    },
}


def visible_to(node, key):
    if key in QUERIES:
        return shared.visible_to(node, key, QUERIES)
    if key in ("qq.recall", "qqbot.recall", "qqbot.send_detail"):
        return node.kind in ("director", "manager", "spokesperson")
    return True


def _bot_channel_for_send(ctx, node, snd_id, adapter="qqbot"):
    send = ctx.store.sends.require(snd_id)
    if not is_primary_director(node) and send.from_node != node.id:
        raise AgentError("forbidden", "不能操作其他节点发出的 QQ 消息")
    route = ctx.store.get_send_route(snd_id) or getattr(send.target, "place", None) or ""
    channel_id = route.partition(":")[0] if ":" in route else None
    if not channel_id:
        raise AgentError("not_found", "缺少原 QQ 发送渠道")
    channel = shared.channel_for(ctx, channel_id, adapter)
    if channel.seen_from != "assistant":
        raise AgentError("forbidden", "本人 QQ 渠道只读")
    return channel


async def run(ctx, node, delivery, key, arguments):
    if key in QUERIES:
        return await shared.run_query(ctx, node, delivery, key, arguments, QUERIES)
    if not visible_to(node, key):
        raise AgentError("forbidden", "当前节点无权调用该 QQ Bot 工具")
    model = BOT_TOOLS[key][0]
    args = model.model_validate(arguments)
    if key == "qq.recall":
        channel = _bot_channel_for_send(ctx, node, args.snd_id, "qq")
        data = await adapter_call(ctx, channel, "POST", f"/v1/recall/{shared.segment(args.snd_id)}")
        return CapabilityCallResult(status="ok", data={**data, "channel_id": channel.id})
    if key == "qqbot.recall":
        channel = _bot_channel_for_send(ctx, node, args.snd_id)
        data = await adapter_call(ctx, channel, "DELETE", f"/v1/send/{shared.segment(args.snd_id)}")
        return CapabilityCallResult(status="ok", data={**data, "channel_id": channel.id})
    if key == "qqbot.send_detail":
        channel = _bot_channel_for_send(ctx, node, args.snd_id)
        data = await adapter_call(ctx, channel, "GET", f"/v1/send/{shared.segment(args.snd_id)}/detail")
        return CapabilityCallResult(status="ok", data={**data, "channel_id": channel.id})
    if args.place_key:
        channel = shared.require_place(ctx, node, delivery, args.place_key, "qqbot")
        place_id = args.place_key.partition(":")[2]
        card = ctx.store.places.get(args.place_key)
        if place_id.startswith("group:") or (card and card.kind == "group"):
            group_openid = place_id.removeprefix("group:")
            data = await adapter_call(ctx, channel, "GET", f"/v1/groups/{shared.segment(group_openid)}/status")
        elif place_id.startswith(("c2c:", "user:")) or (card and card.kind == "direct"):
            user_openid = place_id.removeprefix("c2c:").removeprefix("user:")
            data = await adapter_call(ctx, channel, "GET", f"/v1/users/{shared.segment(user_openid)}/info")
        else:
            raise AgentError("invalid_request", "请指定 QQ Bot 群聊或私聊 place_key")
        return CapabilityCallResult(status="ok", data={**data, "channel_id": channel.id})
    if not is_primary_director(node):
        raise AgentError("forbidden", "仅主主任可查询整个 QQ Bot 账号状态")
    channel = shared.channel_for(ctx, args.channel_id, "qqbot")
    data = await adapter_call(ctx, channel, "GET", "/v1/status")
    return CapabilityCallResult(status="ok", data={**data, "channel_id": channel.id})
