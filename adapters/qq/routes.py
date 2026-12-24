"""核心调用的接口。"""
import hmac
from fastapi import APIRouter, Depends, Request, Query
from pydantic import Field
from hypo_agent.inbox.attachments import AttachmentBatch
from hypo_agent.schema import AdapterCapabilities, AdapterSend, AdapterSent, AgentError, Health, Model, SendStatus
from .source import SourceError, path_id

READ_ONLY = AdapterCapabilities(can_send_sticker=False, can_send=False, can_send_file=False, can_send_voice=False,
                                read_only=True, supports_topics=False, reports_members=False,
                                adapter_kind="qq", supports_refetch=True)


class TargetRequest(Model):
    name: str = Field(min_length=1)


def _fields(row, names):
    return {k: row[k] for k in names if isinstance(row.get(k), (str, int, bool, float))}


def _result(data, account, conversation, *, message_id=None, context_id=None, members=False, resolve=False):
    if not isinstance(data, dict) or data.get("accountId", account) != account:
        raise AgentError("forbidden", "QQ 返回的账号与渠道不一致")
    key = "candidates" if resolve else "items"
    rows = [data] if message_id else data.get(key)
    if not isinstance(rows, list):
        raise AgentError("unavailable", "QQ 查询列表无效")
    items = []
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]
                or row.get("accountId") != account or conversation and row.get("conversationId") != conversation):
            raise AgentError("forbidden", "QQ 返回的账号或会话与查询不一致")
        item = _fields(row, ("id", "accountId", "conversationId", "sourceId", "kind", "title", "displayName",
                             "remark", "source", "senderId", "timestamp", "text", "direction", "recallState"))
        metadata = row.get("metadata")
        if isinstance(metadata, dict):
            item.update(_fields(metadata, ("senderName", "groupCard", "displayName", "remark")))
        if isinstance(row.get("quote"), dict):
            item["quote"] = _fields(row["quote"], ("messageId", "sourceInnerId", "summary", "text"))
        items.append(item)
    if message_id:
        if items[0]["id"] != message_id:
            raise AgentError("forbidden", "QQ 原消息编号与查询不一致")
        return items[0]
    if context_id:
        index = data.get("targetIndex")
        if index is None:
            index = next((i for i, row in enumerate(items) if row["id"] == context_id), -1)
        if type(index) is not int or not 0 <= index < len(items) or items[index]["id"] != context_id:
            raise AgentError("forbidden", "QQ 前后文目标与查询不一致")
    result = _fields(data, ("source", "searchScope", "coverage", "targetIndex", "nextCursor", "hasMore", "status"))
    if resolve:
        result["targetId"] = data.get("targetId")
        if result["targetId"] is not None and result["targetId"] not in [row["id"] for row in items]:
            raise AgentError("forbidden", "QQ 目标不在候选列表中")
    if members:
        result.update(coverage="observed_senders", scope="历史发言人")
    return {**result, key: items}


def register(app, adapter, channel):
    async def auth(request: Request):
        given = (request.headers.get("authorization") or "").encode()
        if not hmac.compare_digest(given, f"Bearer {channel.token}".encode()):
            raise AgentError("unauthorized", "QQ 适配器令牌不正确")
        if not channel.enabled:
            raise AgentError("unavailable", "QQ 渠道未启用")

    router = APIRouter(prefix=f"/{channel.id}", dependencies=[Depends(auth)])

    def sender():
        if channel.seen_from != "assistant" or channel.id not in adapter.senders:
            raise AgentError("forbidden", "QQ 渠道只收不发（read_only）")
        return adapter.senders[channel.id]

    @router.post("/v1/send", response_model=AdapterSent)
    async def send(body: AdapterSend):
        result = await sender().run(body.snd_id, body)
        return AdapterSent(channel_message_id=result.channel_message_id)

    @router.get("/v1/send/{snd_id}", response_model=SendStatus)
    async def status(snd_id: str):
        if channel.id not in adapter.senders:
            return SendStatus(state="not_seen")
        return await sender().run(snd_id)

    @router.post("/v1/recall/{snd_id}")
    async def recall(snd_id: str):
        return await sender().recall(snd_id)

    @router.get("/v1/capabilities", response_model=AdapterCapabilities)
    async def capabilities():
        return sender().capabilities() if channel.id in adapter.senders else READ_ONLY

    @router.get("/v1/qq/attachments", response_model=AttachmentBatch)
    async def attachments(message_id: str, account: str | None = None):
        return await adapter.fetch_attachments(channel.id, message_id, account=account)

    binding = adapter.bindings[channel.id]

    async def read(resource, conversation=None, *, message_id=None, context_id=None, members=False, **params):
        if conversation is not None and (not conversation.strip() or conversation in binding.exclude_places
                or binding.include_places and conversation not in binding.include_places):
            raise AgentError("forbidden", "该会话不在 QQ 渠道读取范围内")
        try:
            if members:
                if not conversation.startswith("group:"):
                    raise AgentError("invalid_request", "请指定 QQ 群")
                resource = f"conversations/{path_id(conversation)}/members"
            elif message_id or context_id:
                resource = "messages/" + path_id(message_id or context_id) + ("/context" if context_id else "")
            elif conversation:
                params["conversationId"] = conversation
            data = await adapter.source.query(binding.account, resource, **params)
        except SourceError as exc:
            if exc.code == "INVALID_CURSOR":
                raise AgentError("invalid_request", "INVALID_CURSOR，快照已变化，请去掉 cursor 从第一页重新翻页") from None
            code = {400: "invalid_request", 403: "forbidden", 404: "not_found", 422: "invalid_request"}.get(
                exc.status, "unavailable")
            raise AgentError(code, f"QQ 查询失败（{exc.code}）", code == "unavailable") from None
        return _result(data, binding.account, conversation, message_id=message_id, context_id=context_id,
                       members=members, resolve=resource == "resolve-target")

    @router.get("/v1/qq/messages")
    async def messages(conversationId: str, query: str | None = None, cursor: str | None = None,
                       limit: int = Query(50, ge=1, le=200)):
        return await read("messages", conversationId, query=query, cursor=cursor, limit=limit)

    @router.get("/v1/qq/search")
    async def search(conversationId: str, q: str = Query(min_length=1), cursor: str | None = None,
                     limit: int = Query(50, ge=1, le=200)):
        return await read("search", conversationId, q=q, cursor=cursor, limit=limit)

    @router.get("/v1/qq/messages/{message_id}")
    async def message(message_id: str, conversationId: str):
        return await read("message", conversationId, message_id=message_id)

    @router.get("/v1/qq/messages/{message_id}/context")
    async def context(message_id: str, conversationId: str, before: int = Query(5, ge=0, le=50),
                      after: int = Query(5, ge=0, le=50)):
        return await read("context", conversationId, context_id=message_id, before=before, after=after)

    @router.get("/v1/qq/conversations/{conversation_id}/members")
    async def members(conversation_id: str, cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        return await read("members", conversation_id, members=True, cursor=cursor, limit=limit)

    @router.get("/v1/qq/contacts")
    async def contacts(query: str | None = None, cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        return await read("contacts", query=query, cursor=cursor, limit=limit)

    @router.get("/v1/qq/conversations")
    async def conversations(query: str | None = None, cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        return await read("conversations", query=query, cursor=cursor, limit=limit)

    @router.post("/v1/qq/resolve-target")
    async def resolve_target(body: TargetRequest):
        return await read("resolve-target", name=body.name)

    @router.get("/v1/health/detail")
    async def health_detail():
        return await adapter.health_detail(channel.id)

    @router.get("/v1/health", response_model=Health)
    async def health():
        return adapter.health(channel.id)

    app.include_router(router)
