"""HTTP endpoints exposed by the generic Hypo-Channel v1 adapter to Core."""
from __future__ import annotations

import hmac
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from .service import ConfirmedSendFailed

from hypo_agent.inbox.attachments import AttachmentBatch
from hypo_agent.schema import AdapterCapabilities, AdapterSend, AdapterSent, AgentError, Health, SendStatus
from hypo_agent.schema.channel_v1 import (
    ChannelCapabilities,
    ContactRequestDecision,
    ExtensionActionRequest,
    ResolveTargetRequest,
    TypingRequest,
    WriteReceipt,
)


def register(app, adapter, channel) -> None:
    async def auth(request: Request):
        given = (request.headers.get("authorization") or "").encode()
        if not hmac.compare_digest(given, f"Bearer {channel.token}".encode()):
            raise AgentError("unauthorized", "Hypo-Channel 适配器令牌不正确")
        if not channel.enabled:
            raise AgentError("unavailable", "Hypo-Channel 渠道未启用")

    router = APIRouter(prefix=f"/{channel.id}", dependencies=[Depends(auth)])

    @router.post("/v1/send", response_model=AdapterSent)
    async def send(body: AdapterSend):
        try:
            result = await adapter.send(channel.id, body)
        except ConfirmedSendFailed as exc:
            return JSONResponse(
                status_code=503,
                content=exc.error.model_dump(mode="json"),
                headers={"X-Hypo-Send-Outcome": "not_sent"},
            )
        return AdapterSent(channel_message_id=result.channel_message_id)

    @router.get("/v1/send/{snd_id}", response_model=SendStatus)
    async def status(snd_id: str):
        try:
            return await adapter.send_status(channel.id, snd_id)
        except ConfirmedSendFailed as exc:
            return JSONResponse(
                status_code=503,
                content=exc.error.model_dump(mode="json"),
                headers={"X-Hypo-Send-Outcome": "not_sent"},
            )

    @router.get("/v1/capabilities", response_model=AdapterCapabilities)
    async def capabilities():
        return adapter.capabilities(channel.id)

    @router.get("/v1/channel/capabilities", response_model=ChannelCapabilities)
    async def channel_capabilities():
        return adapter.raw_capabilities(channel.id)

    @router.get("/v1/channel/attachments", response_model=AttachmentBatch)
    async def attachments(
        asset_id: list[str] = Query(..., alias="asset_id"),
        variant: Literal["preview", "original"] = Query("original"),
    ):
        return await adapter.fetch_attachments(channel.id, asset_ids=asset_id, variant=variant)

    @router.post("/v1/accounts/{account_id}/conversations/{conversation_id}/typing", response_model=WriteReceipt)
    async def typing_native(account_id: str, conversation_id: str, body: TypingRequest):
        return await adapter.typing(channel.id, conversation_id, body)

    @router.post("/v1/channel/typing", response_model=WriteReceipt)
    async def typing_alias(conversation_id: str, body: TypingRequest):
        return await adapter.typing(channel.id, conversation_id, body)

    @router.get("/v1/channel/contact-requests")
    async def list_contact_requests():
        return await adapter.list_contact_requests(channel.id)

    @router.post("/v1/channel/contact-requests/{request_id}/decision", response_model=WriteReceipt)
    async def decide_contact_request(request_id: str, body: ContactRequestDecision):
        return await adapter.decide_contact_request(channel.id, request_id, body)

    @router.post("/v1/channel/actions/{action}", response_model=WriteReceipt)
    async def call_extension(action: str, body: ExtensionActionRequest):
        return await adapter.call_extension(channel.id, action, body)

    @router.get("/v1/channel/conversations")
    async def list_conversations(query: str = "", cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        return await adapter.list_conversations(channel.id, query=query, cursor=cursor, limit=limit)

    @router.post("/v1/channel/resolve-target")
    async def resolve_target(body: ResolveTargetRequest):
        return await adapter.resolve_target(channel.id, body)

    @router.get("/v1/channel/forwards/{forward_id}")
    async def get_forward(forward_id: str):
        return await adapter.get_forward(channel.id, forward_id)

    @router.get("/v1/health/detail")
    async def health_detail():
        return await adapter.health_detail(channel.id)

    @router.get("/v1/health", response_model=Health)
    async def health():
        return adapter.health(channel.id)

    app.include_router(router)
