"""微信渠道接口。只使用渠道绑定的上游账号。"""
import hmac
import asyncio
from uuid import uuid4
from .friend_requests import TERMINAL_OPERATION_STATES
from typing import Literal
from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from hypo_agent.shared.wechat_social import MODELS, Privacy
from hypo_agent.schema import AdapterCapabilities, AdapterSend, AdapterSent, AgentError, Health, SendStatus
from hypo_agent.inbox.attachments import AttachmentBatch
from .service import ConfirmedNotSent
from .source import SourceError, path_id
from . import social, stickers


class TargetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1)


async def read_result(request):
    try:
        data = await request
    except SourceError as exc:
        if exc.code == "timeout":
            raise AgentError("unavailable", "微信查询超时", retryable=True) from None
        code = {400: "invalid_request", 401: "unauthorized", 403: "forbidden", 404: "not_found",
                409: "invalid_request", 422: "invalid_request", 429: "rate_limited"}.get(exc.status, "unavailable")
        if exc.code == "invalid_id":
            code = "invalid_request"
        raise AgentError(code, f"微信查询失败（{exc.code}）", code in ("rate_limited", "unavailable")) from None
    if not isinstance(data, dict):
        raise AgentError("unavailable", "微信查询结果无效")
    return data


class SocialRequest(BaseModel):
    tool: str
    args: dict
    idempotency_key: str = Field(min_length=1)


class ContactAccept(BaseModel):
    privacy: Privacy | None = None
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    expected_version: str = Field(alias="expectedVersion", min_length=1, max_length=200)


class ChannelAction(BaseModel):
    channel_id: str | None = None


class Typing(ChannelAction):
    conversation_id: str
    active: bool
    mode: Literal["typing", "recording"] = "typing"


class Forward(ChannelAction):
    target: str
    message_ids: list[str] = Field(min_length=1)
    mode: Literal["combine", "separate"] = "separate"
    source_thread_id: str | None = None
    title: str | None = None
    note: str | None = None
    idempotency_key: str | None = None


class Recall(ChannelAction):
    message_id: str
    server_id: str | None = None
    conversation_id: str | None = None
    idempotency_key: str | None = None


class Transfer(BaseModel):
    account: str | None = None
    quality: Literal["best", "original", "standard", "normal", "encoded", "thumbnail"] = "best"
    asset_id: str | None = None


def register(app, adapter, channel):
    async def auth(request: Request):
        given = (request.headers.get("authorization") or "").encode()
        if not hmac.compare_digest(given, f"Bearer {channel.token}".encode()):
            raise AgentError("unauthorized", "微信适配器令牌不正确")
        if not channel.enabled:
            raise AgentError("unavailable", "微信渠道未启用")

    router = APIRouter(prefix=f"/{channel.id}", dependencies=[Depends(auth)])

    @router.post("/v1/send", response_model=AdapterSent)
    async def send(body: AdapterSend):
        try:
            return await adapter.send(channel.id, body)
        except ConfirmedNotSent as exc:
            return JSONResponse(status_code=503, content=exc.error.model_dump(mode="json"),
                                headers={"X-Hypo-Send-Outcome": "not_sent"})

    @router.get("/v1/send/{snd_id}", response_model=SendStatus)
    async def status(snd_id: str, response: Response):
        result = await adapter.send_status(channel.id, snd_id)
        if result.state == "not_seen" and adapter.confirmed_not_sent(channel.id, snd_id):
            response.headers["X-Hypo-Send-Outcome"] = "not_sent"
        return result

    @router.get("/v1/capabilities", response_model=AdapterCapabilities)
    async def capabilities():
        await adapter.ensure_health()
        return adapter.capabilities(channel.id)

    @router.get("/v1/wechat/attachments", response_model=AttachmentBatch)
    async def attachments(message_id: str, account: str | None = None):
        return await adapter.fetch_attachments(channel.id, message_id, account=account, allow_empty=True)

    binding = adapter.bindings[channel.id][0]
    account = binding.account
    scoped = bool(binding.include_places or binding.exclude_places)

    def check_place(conversation_id):
        if not conversation_id.strip() or not adapter.accepts_place(channel.id, conversation_id):
            raise AgentError("forbidden", "该会话不在渠道读取范围内")

    async def scoped_result(conversation_id, request, *, message_id=None):
        data = await read_result(request)
        if message_id is not None and data.get("id") != message_id:
            raise AgentError("unavailable", "微信原消息编号与查询不匹配")
        rows = [data] if message_id is not None else data.get("items")
        if not isinstance(rows, list):
            raise AgentError("unavailable", "微信查询列表无效")
        for row in rows:
            if (not isinstance(row, dict) or row.get("accountId", account) != account
                    or row.get("conversationId") != conversation_id):
                raise AgentError("forbidden", "微信结果与查询会话不匹配")
        return data

    async def sender_for(body, place):
        if body.channel_id and body.channel_id != channel.id:
            raise AgentError("forbidden", "微信渠道不匹配")
        await adapter.ensure_health()
        if not adapter.can_send(channel.id) or not (binding.send_allow_all or place in binding.send_allowlist):
            raise AgentError("forbidden", "当前渠道不能向此会话发送")
        return adapter.senders[channel.id]

    async def original(message_id, conversation=None):
        data = await read_result(adapter.source.message(account, message_id))
        place = data.get("conversationId")
        if (not place or data.get("accountId", account) != account or data.get("id") != message_id
                or conversation and conversation != place):
            raise AgentError("forbidden", "原消息所属会话或账号不匹配")
        check_place(place)
        return data

    async def receipt(sender, data):
        operation_id = data.get("operationId") or data.get("id")
        deadline = asyncio.get_running_loop().time() + binding.send_poll_timeout_s
        while asyncio.get_running_loop().time() < deadline:
            if data.get("final", data.get("state") in TERMINAL_OPERATION_STATES):
                break
            if not operation_id:
                raise AgentError("unavailable", "微信未返回操作编号")
            await asyncio.sleep(binding.send_poll_interval_s)
            data = await read_result(sender.operation_status(account, operation_id))
        if "operationId" not in data and not operation_id:
            raise AgentError("unavailable", "微信未返回操作编号")
        data.setdefault("operationId", operation_id)
        data.setdefault("final", data.get("state") in TERMINAL_OPERATION_STATES)
        return data

    @router.post("/v1/wechat/social")
    async def manage(body: SocialRequest):
        try:
            args = MODELS[body.tool].model_validate(body.args)
        except KeyError:
            raise AgentError("invalid_request", "未知微信社交工具") from None
        except ValidationError as exc:
            error = exc.errors()[0]
            field = ".".join(map(str, error["loc"]))
            raise AgentError("invalid_request", f"{field} {error['msg']}".strip()) from None
        return await read_result(social.run(adapter, channel.id, args, body.idempotency_key, receipt))

    @router.post("/v1/wechat/stickers/cloud")
    async def cloud(body: stickers.CloudRequest):
        try:
            return await stickers.run(adapter, channel.id, body)
        except SourceError as exc:
            if exc.status in (409, 412):
                raise AgentError("duplicate", "微信收藏版本冲突，请重新对账后再操作") from None
            code = {400: "invalid_request", 403: "forbidden", 404: "not_found"}.get(exc.status, "unavailable")
            raise AgentError(code, f"微信表情操作失败（{exc.code}）") from None

    @router.get("/v1/wechat/stickers/media/{media_id}/content")
    async def sticker_content(media_id: str):
        await adapter.ensure_health()
        if not adapter.can_send(channel.id):
            raise AgentError("forbidden", "当前账号不可下载微信收藏")
        try:
            content, mime, _ = await adapter.senders[channel.id].media_content(
                account, media_id, adapter.config.attachment_max_bytes)
        except SourceError as exc:
            raise AgentError("unavailable", f"微信表情下载失败（{exc.code}）") from None
        return Response(bytes(content), media_type=mime)

    @router.put("/v1/wechat/typing")
    async def typing(body: Typing):
        if body.conversation_id.endswith("@chatroom"):
            raise AgentError("invalid_request", "仅支持微信私聊输入状态")
        sender = await sender_for(body, body.conversation_id)
        return await read_result(sender.typing(account, body.conversation_id, body.active, body.mode))

    @router.post("/v1/wechat/forwards")
    async def forward(body: Forward):
        sender = await sender_for(body, body.target)
        fields = {"destination": body.target, "messageIds": body.message_ids, "mode": body.mode,
                  "title": body.title, "note": body.note, "sourceThreadId": body.source_thread_id}
        if scoped or body.source_thread_id:
            for mid in body.message_ids:
                await original(mid, body.source_thread_id)
        payload = {k: v for k, v in fields.items() if v is not None}
        data = await read_result(sender.forward(account, payload, body.idempotency_key or uuid4().hex))
        return await receipt(sender, data)

    @router.post("/v1/wechat/recall")
    async def recall(body: Recall):
        server_id = body.server_id
        place = body.conversation_id
        if not server_id or place or scoped or not binding.send_allow_all:
            row = await original(body.message_id, place)
            place = row["conversationId"]
            server_id = server_id or str((row.get("sourceIds") or {}).get("serverId") or "")
        sender = await sender_for(body, place)
        if not server_id or server_id == "0":
            raise AgentError("invalid_request", "原消息缺少 serverId")
        key = body.idempotency_key or uuid4().hex
        data = await read_result(sender.recall(account, body.message_id, server_id, key))
        return await receipt(sender, data)

    @router.get("/v1/wechat/moments/{moment_id}/article")
    async def moment_article(moment_id: str):
        return await read_result(adapter.source.get(
            f"/v1/accounts/{path_id(account)}/moments/{path_id(moment_id)}/article"))

    @router.get("/v1/wechat/messages/{message_id}/article")
    async def article(message_id: str, account_id: str | None = Query(None, alias="account"),
                      conversation_id: str | None = None):
        if account_id and account_id != account:
            raise AgentError("not_found", "该账号与消息渠道不匹配")
        if scoped or conversation_id:
            await original(message_id, conversation_id)
        return await read_result(adapter.source.article(account, message_id))

    @router.post("/v1/wechat/messages/{message_id}/media-transfers", response_model=AttachmentBatch)
    async def transfer(message_id: str, body: Transfer):
        try:
            return await adapter.fetch_attachments(channel.id, message_id, account=body.account,
                                                   quality=body.quality, asset_id=body.asset_id)
        except SourceError as exc:
            raise AgentError("unavailable", f"微信媒体拉取失败（{exc.code}）") from None

    @router.get("/v1/wechat/messages")
    async def messages(conversationId: str, query: str | None = None, cursor: str | None = None,
                       limit: int = Query(50, ge=1, le=200)):
        check_place(conversationId)
        return await scoped_result(conversationId, adapter.source.messages(
            account, conversationId, query=query, cursor=cursor, limit=limit))

    @router.get("/v1/wechat/search")
    async def search(conversationId: str, q: str = Query(min_length=1), cursor: str | None = None,
                     limit: int = Query(50, ge=1, le=200)):
        check_place(conversationId)
        return await scoped_result(conversationId, adapter.source.search(
            account, conversationId, q=q, cursor=cursor, limit=limit))

    @router.get("/v1/wechat/messages/{message_id}")
    async def message(message_id: str, conversationId: str):
        check_place(conversationId)
        return await scoped_result(conversationId, adapter.source.message(account, message_id), message_id=message_id)

    @router.get("/v1/wechat/messages/{message_id}/context")
    async def context(message_id: str, conversationId: str, before: int = Query(5, ge=0, le=50),
                      after: int = Query(5, ge=0, le=50)):
        check_place(conversationId)
        return await scoped_result(conversationId, adapter.source.context(account, message_id, before=before, after=after))

    @router.get("/v1/wechat/conversations/{conversation_id}/members")
    async def members(conversation_id: str, cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        check_place(conversation_id)
        return await scoped_result(conversation_id, adapter.source.members(
            account, conversation_id, cursor=cursor, limit=limit))

    @router.get("/v1/wechat/contacts")
    async def contacts(query: str | None = None, cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        return await read_result(adapter.source.contacts(account, query=query, cursor=cursor, limit=limit))

    @router.get("/v1/wechat/conversations")
    async def conversations(query: str | None = None, cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        return await read_result(adapter.source.conversations(account, query=query, cursor=cursor, limit=limit))

    @router.post("/v1/wechat/resolve-target")
    async def resolve_target(body: TargetRequest):
        return await read_result(adapter.source.resolve_target(account, body.name))

    @router.get("/v1/contact-requests")
    async def contact_requests(direction: Literal["incoming", "outgoing"] = "incoming", actionable: bool | None = True,
                               search: str | None = None, limit: int = Query(50, ge=1, le=200), cursor: str | None = None):
        return await adapter.friend_requests.list(channel.id, direction=direction, actionable=actionable,
                                                  limit=limit, cursor=cursor, search=search)

    @router.get("/v1/contact-requests/{request_id}")
    async def contact_request(request_id: str):
        return await adapter.friend_requests.list(channel.id, request_id=request_id)

    @router.post("/v1/contact-requests/{request_id}/accept", status_code=202)
    async def accept_contact_request(request_id: str, body: ContactAccept,
                                     idempotency_key: str | None = Header(default=None, max_length=200)):
        return await adapter.friend_requests.accept(channel.id, request_id, expected_version=body.expected_version,
                                                    key=idempotency_key,
                                                    privacy=body.privacy.model_dump(by_alias=True) if body.privacy else None)

    @router.get("/v1/operations/{operation_id}")
    async def operation(operation_id: str):
        return await adapter.friend_requests.operation(channel.id, operation_id)

    @router.get("/v1/health", response_model=Health)
    async def health():
        return adapter.health(channel.id)

    @router.get("/v1/health/detail")
    async def health_detail():
        # 核心只认 Health 的三个字段；跳过计数等补充状态放在这里，只有 id 和异常类型，没有正文。
        return adapter.diagnostics(channel.id)

    app.include_router(router)
