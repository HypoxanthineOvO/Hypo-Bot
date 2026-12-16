"""微信助手小号的好友申请提醒：适配器去重后送来，核心转成交主主任的内部事件。"""
from fastapi import APIRouter, Depends
from pydantic import Field

from hypo_agent.core.auth import channel_auth
from hypo_agent.schema import AgentError, Model

FRIEND_REQUEST_TYPE = "wechat_friend_request"


class FriendRequestNotice(Model):
    account: str = Field(min_length=1, max_length=128)
    request_id: str = Field(min_length=1, max_length=200)
    version: str = Field(min_length=1, max_length=200)
    peer_id: str | None = Field(default=None, max_length=128)
    display_name: str | None = Field(default=None, max_length=128)
    nickname: str | None = Field(default=None, max_length=128)
    message: str | None = Field(default=None, max_length=500)
    state: str | None = Field(default=None, max_length=64)


class FriendRequestAccepted(Model):
    evt_id: str


def notice_summary(body: FriendRequestNotice) -> str:
    name = body.display_name or body.nickname or "对方"
    nickname = f"（昵称：{body.nickname}）" if body.nickname and body.nickname != name else ""
    greeting = f"验证留言：{body.message}" if body.message else "没有验证留言"
    return (
        f"助手微信小号收到一条新的好友申请：{name}{nickname}。{greeting}。\n"
        f"申请编号 {body.request_id}，版本 {body.version}。\n"
        "请简要告诉老板是谁、说了什么，问老板是否通过。只有老板在私聊里明确同意后，"
        "才能用 capability.call 调用 wechat.contact_requests.accept（带 request_id 和 expected_version）；"
        "不要自行通过，也不要在群里处理。"
    )


async def ingest(ctx, channel_id: str, body: FriendRequestNotice):
    channel = next((c for c in ctx.config.current.channels.channels if c.id == channel_id and c.enabled), None)
    if channel is None or channel.seen_from != "assistant":
        raise AgentError("forbidden", "只有助手渠道可以提交好友申请提醒")
    payload = {
        "to": "director", "type": FRIEND_REQUEST_TYPE, "expect": "note",
        "summary": notice_summary(body), "channel_id": channel_id,
        **body.model_dump(mode="json", exclude_none=True),
    }
    key = f"{FRIEND_REQUEST_TYPE}:{channel_id}:{body.request_id}:{body.version}"
    event = await ctx.inbox.internal("system", key, payload)
    return FriendRequestAccepted(evt_id=event.id)


def register(ctx, app):
    router = APIRouter(dependencies=[Depends(channel_auth(ctx))])

    @router.post("/v1/channels/{channel_id}/friend-requests", response_model=FriendRequestAccepted)
    async def friend_request(channel_id: str, body: FriendRequestNotice):
        return await ingest(ctx, channel_id, body)

    app.include_router(router)
