"""Tests validating the reusable Hypo-Channel v1 conformance suite against an in-memory server."""
from __future__ import annotations

from datetime import datetime, timezone
import json

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse, Response, StreamingResponse
import httpx

from adapters.channel.conformance import make_test_png, run_conformance
from hypo_agent.schema.channel_v1 import (
    AckRequest,
    AccountsResponse,
    AssetMeta,
    ChannelAccount,
    ChannelCapabilities,
    ChannelEvent,
    ContactRequestDecision,
    ContactRequestPayload,
    ContactRequestsPage,
    ContactsCapabilities,
    ConversationAddress,
    ConversationCard,
    ConversationsPage,
    EventsPage,
    ExtensionActionRequest,
    ExtensionActionSpec,
    GapError,
    GroupCapabilities,
    MessageCapabilities,
    PresenceCapabilities,
    ResolveTargetRequest,
    ResolveTargetResponse,
    SendCapabilities,
    SendMessageRequest,
    TypingRequest,
    WriteReceipt,
)


def make_fake_channel_app() -> FastAPI:
    app = FastAPI()
    now = datetime.now(timezone.utc)

    accounts = {
        "qq-small": ChannelAccount(
            platform="qq",
            account_id="qq-small",
            role="hybrid",
            native_self_id="100002002",
            status="live",
            display_name="小号",
        ),
        "qq-owner": ChannelAccount(
            platform="qq",
            account_id="qq-owner",
            role="observer",
            native_self_id="100001",
            status="live",
            display_name="大号",
        ),
    }
    group_addr = ConversationAddress(
        platform="qq",
        account_id="qq-small",
        conversation_id="100001001",
        kind="group",
    )
    conversations = [
        ConversationCard(
            address=group_addr,
            title="测试交流群",
            human_id="100001001",
            aliases=["测试群"],
            member_count=12,
            last_active_at=now,
        )
    ]
    orig_png = make_test_png(200, 100)
    prev_png = make_test_png(100, 50)
    asset_meta = AssetMeta(
        asset_id="asset-img-1",
        kind="image",
        mime="image/png",
        size=len(orig_png),
        name="demo.png",
        width=200,
        height=100,
        original_width=200,
        original_height=100,
        preview_width=100,
        preview_height=50,
        original_available=True,
        status="available",
    )
    events = [
        ChannelEvent(
            cursor="10",
            event_id="evt-10",
            type="message.created",
            platform="qq",
            account_id="qq-small",
            occurred_at=now,
            address=group_addr,
            payload={"message_id": "m-10", "direction": "incoming", "blocks": [{"type": "text", "text": "hi"}]},
        )
    ]
    contact_requests = {
        "req-1": ContactRequestPayload(
            request_id="req-1",
            request_kind="friend",
            version="v1",
            requester_id="200002",
            requester_name="张三",
            message="我是张三",
            state="pending",
        )
    }
    idempotency: dict[str, WriteReceipt] = {}
    tasks: dict[str, WriteReceipt] = {}
    acks: dict[str, str] = {}
    seq = 0

    def require_writable(account_id: str) -> ChannelAccount:
        account = accounts.get(account_id)
        if not account:
            raise HTTPException(status_code=404, detail="account not found")
        if account.role == "observer":
            raise HTTPException(status_code=403, detail="observer account is strictly read-only")
        return account

    @app.get("/v1/accounts")
    async def list_accounts():
        return AccountsResponse(accounts=list(accounts.values())).model_dump(mode="json")

    @app.get("/v1/accounts/{account_id}/capabilities")
    async def get_capabilities(account_id: str):
        account = accounts.get(account_id)
        if not account:
            raise HTTPException(status_code=404)
        is_obs = account.role == "observer"
        caps = ChannelCapabilities(
            read_only=is_obs,
            send=SendCapabilities(
                text=not is_obs, markdown=not is_obs, image=not is_obs,
                sticker=not is_obs, forward=not is_obs,
            ),
            message=MessageCapabilities(recall=not is_obs, reply=not is_obs),
            presence=PresenceCapabilities(typing_indicator=not is_obs),
            contacts=ContactsCapabilities(search=True, manage_requests=not is_obs),
            group=GroupCapabilities(members=True, announcements=True, files=True),
            extensions=[
                ExtensionActionSpec(
                    name="qq.essence_list",
                    description="List QQ group essence messages",
                    effect="read",
                    input_schema={"type": "object", "properties": {"group_id": {"type": "string"}}},
                )
            ],
        )
        return caps.model_dump(mode="json")

    @app.get("/v1/accounts/{account_id}/conversations")
    async def list_conversations(account_id: str, query: str = Query("")):
        if account_id not in accounts:
            raise HTTPException(status_code=404)
        q = query.casefold()
        matched = [
            card for card in conversations
            if not q or q in card.title.casefold() or q in (card.human_id or "") or any(q in a.casefold() for a in card.aliases)
        ]
        return ConversationsPage(items=matched).model_dump(mode="json")

    @app.post("/v1/accounts/{account_id}/resolve-target")
    async def resolve_target(account_id: str, body: ResolveTargetRequest):
        if account_id not in accounts:
            raise HTTPException(status_code=404)
        q = body.query.casefold()
        matched = [
            card for card in conversations
            if q in card.title.casefold() or q in (card.human_id or "") or any(q in a.casefold() for a in card.aliases)
        ]
        if len(matched) == 1:
            resp = ResolveTargetResponse(status="matched", address=matched[0].address, candidates=matched)
        elif matched:
            resp = ResolveTargetResponse(status="ambiguous", candidates=matched)
        else:
            resp = ResolveTargetResponse(status="not_found")
        return resp.model_dump(mode="json")

    @app.post("/v1/accounts/{account_id}/messages")
    async def send_message(
        account_id: str,
        body: SendMessageRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
    ):
        nonlocal seq
        require_writable(account_id)
        if idempotency_key in idempotency:
            existing = idempotency[idempotency_key]
            code = 202 if existing.status == "pending" else 200
            return JSONResponse(status_code=code, content=existing.model_dump(mode="json"))
        seq += 1
        if body.wait_ms == 0:
            task_id = f"task-{seq}"
            receipt = WriteReceipt(idempotency_key=idempotency_key, status="pending", task_id=task_id)
            idempotency[idempotency_key] = receipt
            tasks[task_id] = WriteReceipt(
                idempotency_key=idempotency_key,
                status="succeeded",
                task_id=task_id,
                message_id=f"msg-{seq}",
            )
            return JSONResponse(status_code=202, content=receipt.model_dump(mode="json"))
        receipt = WriteReceipt(
            idempotency_key=idempotency_key,
            status="succeeded",
            message_id=f"msg-{seq}",
            result={"blocks_count": len(body.blocks)},
        )
        idempotency[idempotency_key] = receipt
        return receipt.model_dump(mode="json")

    @app.get("/v1/accounts/{account_id}/tasks/{task_id}")
    async def get_task(account_id: str, task_id: str):
        if account_id not in accounts or task_id not in tasks:
            raise HTTPException(status_code=404)
        return tasks[task_id].model_dump(mode="json")

    @app.get("/v1/accounts/{account_id}/assets/{asset_id}")
    async def get_asset_meta(account_id: str, asset_id: str):
        if account_id not in accounts or asset_id != asset_meta.asset_id:
            raise HTTPException(status_code=404)
        return asset_meta.model_dump(mode="json")

    @app.get("/v1/accounts/{account_id}/assets/{asset_id}/content")
    async def get_asset_content(account_id: str, asset_id: str, variant: str = Query("preview")):
        if account_id not in accounts or asset_id != asset_meta.asset_id:
            raise HTTPException(status_code=404)
        data = prev_png if variant == "preview" else orig_png
        return Response(content=data, media_type="image/png")

    @app.get("/v1/events")
    async def list_events(after: str | None = Query(None)):
        if after is not None and int(after) < 10:
            return JSONResponse(
                status_code=410,
                content=GapError(oldest_cursor="10", latest_cursor=events[-1].cursor).model_dump(mode="json"),
            )
        selected = [e for e in events if after is None or int(e.cursor) > int(after)]
        return EventsPage(events=selected, next_cursor=events[-1].cursor, has_more=False).model_dump(mode="json")

    @app.get("/v1/events/stream")
    async def stream_events():
        async def generate():
            frame = json.dumps(events[0].model_dump(mode="json"))
            yield f"id: {events[0].cursor}\nevent: {events[0].type}\ndata: {frame}\n\n"

        return StreamingResponse(generate(), media_type="text/event-stream")

    @app.post("/v1/consumers/{consumer}/ack")
    async def ack_events(consumer: str, body: AckRequest):
        acks[consumer] = body.cursor
        return {"ok": True, "consumer": consumer, "cursor": body.cursor}

    @app.post("/v1/accounts/{account_id}/conversations/{conversation_id}/typing")
    async def typing(
        account_id: str,
        conversation_id: str,
        body: TypingRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
    ):
        require_writable(account_id)
        return WriteReceipt(
            idempotency_key=idempotency_key,
            status="succeeded",
            result={"conversation_id": conversation_id, "active": body.active, "mode": body.mode},
        ).model_dump(mode="json")

    @app.get("/v1/accounts/{account_id}/contact-requests")
    async def list_contact_requests(account_id: str):
        if account_id not in accounts:
            raise HTTPException(status_code=404)
        return ContactRequestsPage(items=list(contact_requests.values())).model_dump(mode="json")

    @app.post("/v1/accounts/{account_id}/contact-requests/{request_id}/decision")
    async def decide_contact_request(
        account_id: str,
        request_id: str,
        body: ContactRequestDecision,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
    ):
        require_writable(account_id)
        req = contact_requests.get(request_id)
        if not req:
            raise HTTPException(status_code=404)
        if body.expected_version and req.version and body.expected_version != req.version:
            raise HTTPException(status_code=409, detail="version mismatch")
        req.state = "accepted" if body.decision == "accept" else "rejected"
        return WriteReceipt(
            idempotency_key=idempotency_key,
            status="succeeded",
            result={"request_id": request_id, "state": req.state},
        ).model_dump(mode="json")

    @app.post("/v1/accounts/{account_id}/actions/{action}")
    async def run_extension(
        account_id: str,
        action: str,
        body: ExtensionActionRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
    ):
        require_writable(account_id)
        if action != "qq.essence_list":
            raise HTTPException(status_code=404, detail="unknown extension action")
        return WriteReceipt(
            idempotency_key=idempotency_key,
            status="succeeded",
            result={"action": action, "items": [], "args": body.args},
        ).model_dump(mode="json")

    return app


async def test_fake_gateway_passes_full_hypo_channel_v1_conformance():
    app = make_fake_channel_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://channel.local") as client:
        results = await run_conformance(
            client,
            actor_account="qq-small",
            observer_account="qq-owner",
            conversation_id="100001001",
            conversation_kind="group",
            target_query="测试",
            asset_id="asset-img-1",
            extension_action="qq.essence_list",
            extension_args={"group_id": "100001001"},
            contact_request_id="req-1",
            gap_cursor="1",
        )
    assert all(results.values())
    assert set(results) == {
        "accounts_and_capabilities",
        "conversations_and_resolve",
        "symmetric_blocks_send",
        "idempotency_and_async_wait",
        "asset_preview_and_original",
        "events_sse_ack_and_gap",
        "typing",
        "contact_requests",
        "extension_action",
        "observer_read_only",
    }
