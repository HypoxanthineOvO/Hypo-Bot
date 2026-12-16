"""使用控制台认证的本机通信总机接口。"""
import asyncio

from fastapi import APIRouter, Depends, Query, Request

from hypo_agent.core.auth import console_auth

from .memory import read_memory, search_memory
from .models import (CommsAnswerRequest, CommsAskRequest, CommsAskResponse, CommsCancelRequest,
                     CommsDirectSendNotice, CommsDirectSendResponse, CommsListResponse,
                     CommsUpdateRequest, Inquiry, InquiryStatus, MemoryReadResponse, MemorySearchResponse)


async def until_disconnect(request):
    while (await request.receive())["type"] != "http.disconnect":
        pass


def register_comms(app, ctx):
    service = ctx.comms
    router = APIRouter(prefix="/v1/comms", tags=["comms"], dependencies=[Depends(console_auth(ctx))])

    @router.post("/ask", response_model=CommsAskResponse)
    async def ask(body: CommsAskRequest):
        inquiry = await service.ask_or_send(body)
        return CommsAskResponse(inquiry=inquiry, duplicate=inquiry.duplicate)

    @router.get("/inquiries", response_model=CommsListResponse)
    async def inquiries(status: InquiryStatus | None = None, session_id: str | None = None,
                        place_key: str | None = None, limit: int = Query(50, ge=1, le=200),
                        offset: int = Query(0, ge=0, le=2**63 - 1)):
        return service.list_inquiries(status=status, session_id=session_id, place_key=place_key,
                                      limit=limit, offset=offset)

    @router.get("/inquiries/{inquiry_id}", response_model=Inquiry)
    async def status(inquiry_id: str):
        return service.get(inquiry_id)

    @router.get("/inquiries/{inquiry_id}/wait", response_model=Inquiry)
    async def wait(inquiry_id: str, request: Request, timeout_s: float = Query(30, ge=0, le=300)):
        disconnected = asyncio.create_task(until_disconnect(request))
        polling = asyncio.create_task(service.wait_reply(inquiry_id, timeout_s, claim=False))
        try:
            await asyncio.wait((disconnected, polling), return_when=asyncio.FIRST_COMPLETED)
            if disconnected.done():
                return service.get(inquiry_id)
            inquiry = polling.result()
            return service.claim_reply(inquiry_id) if inquiry.status == "answered" else inquiry
        finally:
            disconnected.cancel()
            polling.cancel()
            await asyncio.gather(disconnected, polling, return_exceptions=True)

    @router.patch("/inquiries/{inquiry_id}", response_model=Inquiry)
    async def update(inquiry_id: str, body: CommsUpdateRequest):
        return service.update(inquiry_id, body)

    @router.post("/inquiries/{inquiry_id}/cancel", response_model=Inquiry)
    async def cancel(inquiry_id: str, body: CommsCancelRequest | None = None):
        return await service.cancel(inquiry_id, body.reason if body else None)

    @router.post("/inquiries/{inquiry_id}/answer", response_model=Inquiry)
    async def answer(inquiry_id: str, body: CommsAnswerRequest):
        return await service.settle_answer(inquiry_id, answer_text=body.answer_text,
            answer_choice=body.answer_choice, via=body.via, source_handle=body.source_handle)

    @router.post("/direct_send_notice", response_model=CommsDirectSendResponse)
    async def direct_notice(body: CommsDirectSendNotice):
        return service.record_direct_send(body)

    @router.get("/memory/search", response_model=MemorySearchResponse)
    async def memory_search(q: str = "", kinds: str | None = None, limit: int = Query(20, ge=1, le=100)):
        return search_memory(ctx, query=q, kinds=kinds, limit=limit)

    @router.get("/memory/{kind}/{item_id}", response_model=MemoryReadResponse)
    async def memory_read(kind: str, item_id: str):
        return read_memory(ctx, kind, item_id)

    app.include_router(router)
