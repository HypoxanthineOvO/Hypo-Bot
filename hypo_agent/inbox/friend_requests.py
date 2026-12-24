"""助手渠道的好友/入群申请提醒：统一支持平台无关 contact.request 并兼容旧微信事件名。"""
from fastapi import APIRouter, Depends
from pydantic import Field

from hypo_agent.core.auth import channel_auth
from hypo_agent.schema import AgentError, Model
from hypo_agent.shared.channels import attachment_adapter

CONTACT_REQUEST_TYPE = "contact.request"
FRIEND_REQUEST_TYPE = "wechat_friend_request"  # Legacy alias for unmigrated WeChat callers


class FriendRequestNotice(Model):
    account: str = Field(min_length=1, max_length=128)
    request_id: str = Field(min_length=1, max_length=200)
    version: str = Field(min_length=1, max_length=200)
    peer_id: str | None = Field(default=None, max_length=128)
    display_name: str | None = Field(default=None, max_length=128)
    nickname: str | None = Field(default=None, max_length=128)
    message: str | None = Field(default=None, max_length=500)
    state: str | None = Field(default=None, max_length=64)
    request_kind: str = Field(default="friend", max_length=32)
    target_conversation_id: str | None = Field(default=None, max_length=200)


class FriendRequestAccepted(Model):
    evt_id: str


def notice_summary(body: FriendRequestNotice, *, channel=None, legacy_wechat: bool = False) -> str:
    name = body.display_name or body.nickname or "对方"
    nickname = f"（昵称：{body.nickname}）" if body.nickname and body.nickname != name else ""
    greeting = f"验证留言：{body.message}" if body.message else "没有验证留言"
    if body.request_kind == "group_join":
        subject = f"加群申请（目标群 {body.target_conversation_id or '未知'}）"
    elif body.request_kind == "group_invite":
        subject = f"入群邀请（目标群 {body.target_conversation_id or '未知'}）"
    else:
        subject = "好友申请"
    channel_label = (getattr(channel, "title", None) or getattr(channel, "platform", None) or getattr(channel, "id", "")).strip()
    if legacy_wechat:
        origin = "助手微信小号"
        action_hint = "wechat.contact_requests.accept（带 request_id 和 expected_version）"
    else:
        origin = f"助手渠道（{channel_label}）" if channel_label else "助手渠道"
        action_hint = "channel.contact_requests.decide（带 request_id、decision 和 expected_version）"
    return (
        f"{origin}收到一条新的{subject}：{name}{nickname}。{greeting}。\n"
        f"申请编号 {body.request_id}，版本 {body.version}。\n"
        "请简要告诉老板是谁、说了什么，问老板是否通过。只有老板在私聊里明确同意后，"
        f"才能用 capability.call 调用 {action_hint}；"
        "不要自行通过，也不要在群里处理。"
    )


async def ingest(ctx, channel_id: str, body: FriendRequestNotice, *, event_type: str | None = None):
    channel = next((c for c in ctx.config.current.channels.channels if c.id == channel_id and c.enabled), None)
    if channel is None or channel.seen_from != "assistant":
        raise AgentError("forbidden", "只有助手渠道可以提交联系人申请提醒")
    is_legacy_wechat = (
        event_type == FRIEND_REQUEST_TYPE
        or (event_type is None and attachment_adapter(channel, ctx) == "wechat")
    )
    resolved_type = event_type or (FRIEND_REQUEST_TYPE if is_legacy_wechat else CONTACT_REQUEST_TYPE)
    payload = {
        "to": "director", "type": resolved_type, "expect": "note",
        "summary": notice_summary(body, channel=channel, legacy_wechat=is_legacy_wechat),
        "channel_id": channel_id,
        **body.model_dump(mode="json", exclude_none=True),
    }
    key = f"{resolved_type}:{channel_id}:{body.request_id}:{body.version}"
    event = await ctx.inbox.internal("system", key, payload)
    return FriendRequestAccepted(evt_id=event.id)


def register(ctx, app):
    router = APIRouter(dependencies=[Depends(channel_auth(ctx))])

    @router.post("/v1/channels/{channel_id}/friend-requests", response_model=FriendRequestAccepted)
    async def friend_request(channel_id: str, body: FriendRequestNotice):
        return await ingest(ctx, channel_id, body)

    @router.post("/v1/channels/{channel_id}/contact-requests", response_model=FriendRequestAccepted)
    async def contact_request(channel_id: str, body: FriendRequestNotice):
        return await ingest(ctx, channel_id, body, event_type=CONTACT_REQUEST_TYPE)

    app.include_router(router)
