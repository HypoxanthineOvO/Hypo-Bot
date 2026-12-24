"""Integration tests for the generic Hypo-Channel v1 adapter."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse, Response, StreamingResponse
import httpx
import pytest
import yaml

from adapters.channel import ChannelAdapterConfig, create_app
from adapters.channel.blocks import adapter_send_to_channel_request, channel_event_to_raw_event
from adapters.channel.conformance import make_test_png
from hypo_agent.config.models import Channel
from hypo_agent.schema import AdapterSend, Content, Delivery, NodeCard, Place, SendContent, ToolInvocation, new_id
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
    EventsPage,
    ExtensionActionRequest,
    ExtensionActionSpec,
    GapError,
    GroupCapabilities,
    MessageCapabilities,
    PresenceCapabilities,
    SendCapabilities,
    SendMessageRequest,
    TypingRequest,
    WriteReceipt,
)


class FakeGatewayState:
    def __init__(self):
        self.now = datetime.now(timezone.utc)
        self.accounts = {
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
        self.events: list[ChannelEvent] = []
        self.sse_batches: list[list[ChannelEvent]] = []
        self.sse_status: int | None = None
        self.acks: list[tuple[str, str]] = []
        self.min_cursor = 10
        self.orig_png = make_test_png(400, 200)
        self.prev_png = make_test_png(200, 100)
        self.voice_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt "
        self.assets: dict[str, tuple[AssetMeta, bytes, bytes]] = {
            "img-1": (
                AssetMeta(
                    asset_id="img-1",
                    kind="image",
                    mime="image/png",
                    size=len(self.orig_png),
                    name="shot.png",
                    original_width=400,
                    original_height=200,
                    preview_width=200,
                    preview_height=100,
                    original_available=True,
                    status="available",
                ),
                self.prev_png,
                self.orig_png,
            ),
            "voice-1": (
                AssetMeta(
                    asset_id="voice-1",
                    kind="audio",
                    mime="audio/wav",
                    size=len(self.voice_bytes),
                    name="v.wav",
                    duration_ms=1500,
                    status="available",
                ),
                self.voice_bytes,
                self.voice_bytes,
            ),
            "pending-img": (
                AssetMeta(asset_id="pending-img", kind="image", mime="image/png", name="late.png", status="pending"),
                self.prev_png,
                self.orig_png,
            ),
        }
        self.contact_requests = {
            "req-1": ContactRequestPayload(
                request_id="req-1",
                request_kind="friend",
                version="v1",
                requester_id="200002",
                requester_name="张三",
                message="申请加好友",
                state="pending",
            )
        }
        self.sent_requests: list[tuple[str, str, SendMessageRequest]] = []
        self.idempotency: dict[str, WriteReceipt] = {}
        self.tasks: dict[str, WriteReceipt] = {}
        self.force_async = False
        self.force_needs_review = False
        self.typing_calls: list[tuple[str, str, TypingRequest]] = []
        self.extension_calls: list[tuple[str, str, dict]] = []
        self.seq = 0


def make_gateway_app(state: FakeGatewayState) -> FastAPI:
    app = FastAPI()

    def require_writable(account_id: str) -> ChannelAccount:
        acc = state.accounts.get(account_id)
        if acc is None:
            raise HTTPException(status_code=404, detail="account not found")
        if acc.role == "observer":
            raise HTTPException(status_code=403, detail="observer is read-only")
        return acc

    @app.get("/v1/accounts")
    async def list_accounts():
        return AccountsResponse(accounts=list(state.accounts.values())).model_dump(mode="json")

    @app.get("/v1/accounts/{account_id}/capabilities")
    async def get_caps(account_id: str):
        acc = state.accounts.get(account_id)
        if acc is None:
            raise HTTPException(status_code=404)
        obs = acc.role == "observer"
        return ChannelCapabilities(
            read_only=obs,
            send=SendCapabilities(text=not obs, markdown=not obs, image=not obs, audio=not obs, sticker=not obs, forward=not obs),
            message=MessageCapabilities(recall=not obs, reply=not obs, edit=not obs),
            presence=PresenceCapabilities(typing_indicator=not obs),
            contacts=ContactsCapabilities(search=True, manage_requests=not obs),
            group=GroupCapabilities(members=True, announcements=True, files=True),
            extensions=[
                ExtensionActionSpec(
                    name="qq.essence_list",
                    description="List QQ group essence messages",
                    effect="read",
                    input_schema={"type": "object", "properties": {"group_id": {"type": "string"}}},
                ),
                ExtensionActionSpec(
                    name="qq.essence_pin",
                    description="Pin a QQ group essence message",
                    effect="write",
                    input_schema={"type": "object", "required": ["message_id"], "properties": {"message_id": {"type": "string"}}},
                ),
            ],
        ).model_dump(mode="json")

    @app.get("/v1/events")
    async def list_events(after: str | None = Query(None), limit: int = Query(200)):
        if after is not None and int(after) < state.min_cursor:
            latest = state.events[-1].cursor if state.events else str(state.min_cursor)
            return JSONResponse(
                status_code=410,
                content=GapError(oldest_cursor=str(state.min_cursor), latest_cursor=latest).model_dump(mode="json"),
            )
        selected = [e for e in state.events if after is None or int(e.cursor) > int(after)][:limit]
        next_cursor = selected[-1].cursor if selected else (state.events[-1].cursor if state.events else None)
        return EventsPage(events=selected, next_cursor=next_cursor, has_more=False).model_dump(mode="json")

    @app.get("/v1/events/stream")
    async def stream_events(after: str | None = Query(None)):
        if state.sse_status is not None:
            return JSONResponse(status_code=state.sse_status, content={"message": "sse disabled"})
        if after is not None and int(after) < state.min_cursor:
            latest = state.events[-1].cursor if state.events else str(state.min_cursor)
            return JSONResponse(
                status_code=410,
                content=GapError(oldest_cursor=str(state.min_cursor), latest_cursor=latest).model_dump(mode="json"),
            )
        batch = state.sse_batches.pop(0) if state.sse_batches else [e for e in state.events if after is None or int(e.cursor) > int(after)]

        async def gen():
            for evt in batch:
                frame = json.dumps(evt.model_dump(mode="json"))
                yield f"id: {evt.cursor}\nevent: {evt.type}\ndata: {frame}\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.post("/v1/consumers/{consumer}/ack")
    async def ack(consumer: str, body: AckRequest):
        state.acks.append((consumer, body.cursor))
        return {"ok": True}

    @app.post("/v1/accounts/{account_id}/messages")
    async def send_message(
        account_id: str,
        body: SendMessageRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
    ):
        require_writable(account_id)
        if idempotency_key in state.idempotency:
            existing = state.idempotency[idempotency_key]
            return JSONResponse(status_code=202 if existing.status == "pending" else 200, content=existing.model_dump(mode="json"))
        state.seq += 1
        state.sent_requests.append((account_id, idempotency_key, body))
        if state.force_needs_review:
            receipt = WriteReceipt(
                idempotency_key=idempotency_key,
                status="needs_review",
                task_id=f"task-{state.seq}",
                error={"code": "unavailable", "message": "upstream crash mid-send", "retryable": False},
            )
            state.idempotency[idempotency_key] = receipt
            return receipt.model_dump(mode="json")
        if state.force_async or body.wait_ms == 0:
            task_id = f"task-{state.seq}"
            pending = WriteReceipt(idempotency_key=idempotency_key, status="pending", task_id=task_id)
            state.idempotency[idempotency_key] = pending
            state.tasks[task_id] = WriteReceipt(
                idempotency_key=idempotency_key,
                status="succeeded",
                task_id=task_id,
                message_id=f"gw-msg-{state.seq}",
            )
            return JSONResponse(status_code=202, content=pending.model_dump(mode="json"))
        receipt = WriteReceipt(
            idempotency_key=idempotency_key,
            status="succeeded",
            message_id=f"gw-msg-{state.seq}",
        )
        state.idempotency[idempotency_key] = receipt
        return receipt.model_dump(mode="json")

    @app.get("/v1/accounts/{account_id}/tasks/{task_id}")
    async def get_task(account_id: str, task_id: str):
        if task_id not in state.tasks:
            raise HTTPException(status_code=404)
        return state.tasks[task_id].model_dump(mode="json")

    @app.get("/v1/accounts/{account_id}/assets/{asset_id}")
    async def asset_meta(account_id: str, asset_id: str):
        entry = state.assets.get(asset_id)
        if not entry:
            raise HTTPException(status_code=404)
        return entry[0].model_dump(mode="json")

    @app.get("/v1/accounts/{account_id}/assets/{asset_id}/content")
    async def asset_content(account_id: str, asset_id: str, variant: str = Query("preview")):
        entry = state.assets.get(asset_id)
        if not entry or entry[0].status != "available":
            raise HTTPException(status_code=404)
        meta, prev_data, orig_data = entry
        return Response(content=prev_data if variant == "preview" else orig_data, media_type=meta.mime or "application/octet-stream")

    @app.post("/v1/accounts/{account_id}/conversations/{conversation_id}/typing")
    async def typing(
        account_id: str,
        conversation_id: str,
        body: TypingRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
    ):
        require_writable(account_id)
        state.typing_calls.append((account_id, conversation_id, body))
        return WriteReceipt(idempotency_key=idempotency_key, status="succeeded").model_dump(mode="json")

    @app.get("/v1/accounts/{account_id}/contact-requests")
    async def list_cr(account_id: str):
        return ContactRequestsPage(items=list(state.contact_requests.values())).model_dump(mode="json")

    @app.post("/v1/accounts/{account_id}/contact-requests/{request_id}/decision")
    async def decide_cr(
        account_id: str,
        request_id: str,
        body: ContactRequestDecision,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
    ):
        require_writable(account_id)
        req = state.contact_requests[request_id]
        req.state = "accepted" if body.decision == "accept" else "rejected"
        return WriteReceipt(
            idempotency_key=idempotency_key,
            status="succeeded",
            result={"request_id": request_id, "state": req.state},
        ).model_dump(mode="json")

    @app.post("/v1/accounts/{account_id}/actions/{action}")
    async def run_ext(
        account_id: str,
        action: str,
        body: ExtensionActionRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
    ):
        if action.endswith("_pin"):
            require_writable(account_id)
        state.extension_calls.append((account_id, action, body.args))
        return WriteReceipt(
            idempotency_key=idempotency_key,
            status="succeeded",
            result={"action": action, "args": body.args},
        ).model_dump(mode="json")

    return app


def _write_core_channels(tmp_path: Path) -> Path:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(exist_ok=True)
    channels = {
        "channels": [
            {
                "id": "qq_small_v1",
                "endpoint": "http://channel-adapter/qq_small_v1",
                "token": "tok-small",
                "seen_from": "assistant",
                "self_account": "qq-small",
                "platform": "qq",
                "role": "hybrid",
                "adapter_kind": "channel_v1",
            },
            {
                "id": "qq_owner_v1",
                "endpoint": "http://channel-adapter/qq_owner_v1",
                "token": "tok-owner",
                "seen_from": "owner",
                "self_account": "qq-owner",
                "platform": "qq",
                "role": "observer",
                "adapter_kind": "channel_v1",
            },
        ]
    }
    (cfg_dir / "channels.yaml").write_text(yaml.safe_dump(channels), encoding="utf-8")
    return cfg_dir


def _make_adapter_cfg(tmp_path: Path, *, use_sse: bool = True, start_from: str = "beginning") -> ChannelAdapterConfig:
    return ChannelAdapterConfig.model_validate({
        "url": "http://127.0.0.1:6380",
        "token": "gw-tok",
        "consumer": "hypo-agent-test",
        "core_files_dir": str(tmp_path / "files"),
        "use_sse": use_sse,
        "start_from": start_from,
        "sse_reconnect_min_s": 0.01,
        "sse_reconnect_max_s": 0.05,
        "poll_interval_s": 0.05,
        "attachment_pending_retry_delays_s": [0.0, 0.0],
        "channels": [
            {
                "channel_id": "qq_small_v1",
                "account_id": "qq-small",
                "platform": "qq",
                "role": "hybrid",
                "native_self_id": "100002002",
                "allow_send": True,
                "allow_send_files": True,
                "send_allow_all": True,
                "send_poll_interval_s": 0.01,
                "send_poll_timeout_s": 1.0,
            },
            {
                "channel_id": "qq_owner_v1",
                "account_id": "qq-owner",
                "platform": "qq",
                "role": "observer",
                "native_self_id": "100001",
                "suppress_places_when_channel_healthy": {"qq_small_v1": ["100001001"]},
            },
        ],
    })


def _group_event(cursor: str, event_id: str, account_id: str, blocks: list[dict], *, event_type: str = "message.created", conv: str = "100001001") -> ChannelEvent:
    return ChannelEvent(
        cursor=cursor,
        event_id=event_id,
        type=event_type,
        platform="qq",
        account_id=account_id,
        occurred_at=datetime.now(timezone.utc),
        address=ConversationAddress(platform="qq", account_id=account_id, conversation_id=conv, kind="group"),
        payload={"message_id": f"m-{event_id}", "direction": "incoming", "sender_id": "u-1", "sender_name": "Alice", "blocks": blocks},
    )


async def test_sse_stream_persist_before_ack_and_gap_resync(tmp_path):
    state = FakeGatewayState()
    e1 = _group_event("10", "e10", "qq-small", [{"type": "text", "text": "hello sse"}])
    e2 = _group_event("11", "e11", "qq-small", [{"type": "text", "text": "second"}])
    state.events = [e1, e2]
    state.sse_batches = [[e1]]

    cfg_dir = _write_core_channels(tmp_path)
    app = create_app(
        cfg_dir, tmp_path / "data", "http://core", _make_adapter_cfg(tmp_path),
        gateway_transport=httpx.ASGITransport(app=make_gateway_app(state)),
        run_loop=False,
    )
    adapter = app.state.adapter
    async with app.router.lifespan_context(app):
        # 1. SSE consume
        received = [evt async for evt, _ in adapter.gateway.stream_events(after=None)]
        assert len(received) == 1
        assert await adapter.handle_event(received[0], ack=True)
        assert adapter.store.get_cursor("__gateway__") == "10"
        assert state.acks[-1] == ("hypo-agent-test", "10")

        # 2. Catchup missed event via cursor
        assert await adapter.catchup_once() == 1
        assert adapter.store.get_cursor("__gateway__") == "11"
        pending = adapter.store.pending("qq_small_v1")
        assert [p.content[0].text for p in pending] == ["hello sse", "second"]

        # 3. 410 gap triggers audit record + safe resync
        adapter.store.set_cursor("__gateway__", "1")
        state.min_cursor = 10
        assert await adapter.catchup_once() == 0
        audits = adapter.store.list_audit(kind="gap")
        assert len(audits) == 1 and audits[0]["detail"]["old_cursor"] == "1"
        assert adapter.store.get_cursor("__gateway__") == "11"

        # 4. SSE 404 triggers poll fallback flag
        state.sse_status = 404
        with pytest.raises(Exception):
            async for _ in adapter.gateway.stream_events(after="11"):
                pass


async def test_symmetric_blocks_and_pending_attachment_retry(tmp_path):
    state = FakeGatewayState()
    blocks = [
        {"type": "reply", "message_id": "m-old", "preview_text": "上一条", "sender_name": "Bob"},
        {"type": "mention", "scope": "user", "user_id": "100002002", "display_name": "小助手"},
        {"type": "text", "text": "帮我看看"},
        {"type": "image", "asset_id": "img-1", "asset": state.assets["img-1"][0].model_dump(mode="json")},
        {"type": "image", "asset_id": "pending-img", "asset": state.assets["pending-img"][0].model_dump(mode="json")},
        {"type": "audio", "asset_id": "voice-1", "is_voice": True, "duration_ms": 1500, "asset": state.assets["voice-1"][0].model_dump(mode="json")},
        {"type": "sticker", "sticker_id": "stk-hi", "label": "挥手"},
        {
            "type": "forward",
            "forward_id": "fwd-1",
            "title": "群聊天",
            "total_count": 20,
            "truncated": True,
            "items": [
                {"sender_name": "Carol", "blocks": [{"type": "text", "text": "第一条"}]},
                {
                    "sender_name": "Dave",
                    "blocks": [{"type": "forward", "title": "内层", "total_count": 1, "truncated": False, "items": [{"sender_name": "Eve", "blocks": [{"type": "text", "text": "嵌套内容"}]}]}],
                },
            ],
        },
        {"type": "extension", "namespace": "qq", "kind": "poke", "data": {"target": "100002002"}},
    ]
    evt = _group_event("10", "e-rich", "qq-small", blocks)
    recall = _group_event("11", "e-rec", "qq-small", [], event_type="message.recalled")
    recall.payload["message_id"] = "m-e-rich"

    cfg_dir = _write_core_channels(tmp_path)
    app = create_app(
        cfg_dir, tmp_path / "data", "http://core", _make_adapter_cfg(tmp_path),
        gateway_transport=httpx.ASGITransport(app=make_gateway_app(state)),
        run_loop=False,
    )
    adapter = app.state.adapter
    async with app.router.lifespan_context(app):
        assert await adapter.handle_event(evt, ack=True)
        assert await adapter.handle_event(recall, ack=True)
        pending = adapter.store.pending("qq_small_v1")
        assert len(pending) == 2
        rich, rec = pending
        assert rich.mentions_assistant is True
        assert rich.reply_to == "m-old"
        assert any(c.type == "image" for c in rich.content)
        assert any(c.type == "voice" for c in rich.content)
        joined = "\n".join(c.text for c in rich.content if c.type == "text" and c.text)
        assert "已截断" in joined and "fwd-1" in joined and "嵌套内容" in joined
        assert "挥手" in joined and "等比缩放预览 200x100（原始 400x200）" in joined
        assert rec.passive_system is True and rec.metadata["recall_of"] == "m-e-rich"

        # Now mark pending-img available and retry pending attachments
        state.assets["pending-img"] = (
            AssetMeta(asset_id="pending-img", kind="image", mime="image/png", size=len(state.prev_png), name="late.png", status="available"),
            state.prev_png,
            state.orig_png,
        )
        emitted = await adapter.retry_pending_attachments(now_ts=1e12)
        assert emitted == 1
        all_pending = adapter.store.pending("qq_small_v1")
        assert any(e.dedup_key.startswith("qq_small_v1:attachment-update:m-e-rich:pending-img") for e in all_pending)

        # Verify original variant refetch works
        orig_batch = await adapter.fetch_attachments("qq_small_v1", asset_ids=["img-1"], variant="original")
        assert orig_batch.items[0].status == "available"
        assert orig_batch.items[0].content.size == len(state.orig_png)

    # Verify outbound AdapterSend -> SendMessageRequest conversion preserves blocks
    send_req = adapter_send_to_channel_request(
        AdapterSend(
            snd_id="s1",
            place_id="group:100001001",
            reply_to="m-1",
            mentions=["200002"],
            content=[SendContent(type="text", text="收到")],
        )
    )
    assert send_req.kind == "group" and send_req.conversation_id == "100001001"
    assert [b.type for b in send_req.blocks] == ["reply", "mention", "text"]


async def test_idempotency_202_needs_review_observer_lock_and_coexistence(tmp_path):
    state = FakeGatewayState()
    cfg_dir = _write_core_channels(tmp_path)
    app = create_app(
        cfg_dir, tmp_path / "data", "http://core", _make_adapter_cfg(tmp_path),
        gateway_transport=httpx.ASGITransport(app=make_gateway_app(state)),
        run_loop=False,
    )
    adapter = app.state.adapter
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://channel-adapter") as client,
    ):
        # 1. Dual-account coexistence: observer suppresses duplicate when primary healthy
        obs_evt = _group_event("10", "obs-1", "qq-owner", [{"type": "text", "text": "dup"}])
        assert await adapter.handle_event(obs_evt, ack=True) is False
        # When primary goes offline, observer falls back!
        state.accounts["qq-small"] = state.accounts["qq-small"].model_copy(update={"status": "offline"})
        adapter.accounts["qq-small"] = state.accounts["qq-small"]
        obs_evt2 = _group_event("11", "obs-2", "qq-owner", [{"type": "text", "text": "fallback"}])
        assert await adapter.handle_event(obs_evt2, ack=True) is True

        # 2. Observer write operations strictly locked with 403
        obs_headers = {"Authorization": "Bearer tok-owner"}
        assert (await client.post("/qq_owner_v1/v1/send", headers=obs_headers, json={"snd_id": "x1", "place_id": "100001001", "content": [{"type": "text", "text": "no"}]})).status_code == 403
        assert (await client.post("/qq_owner_v1/v1/channel/typing?conversation_id=100001001", headers=obs_headers, json={"active": True})).status_code == 403
        assert (await client.post("/qq_owner_v1/v1/channel/contact-requests/req-1/decision", headers=obs_headers, json={"decision": "accept"})).status_code == 403
        assert (await client.post("/qq_owner_v1/v1/channel/actions/qq.essence_pin", headers=obs_headers, json={"args": {"message_id": "m1"}})).status_code == 403

        # 3. Async 202 send polls task to terminal succeeded
        small_headers = {"Authorization": "Bearer tok-small"}
        state.force_async = True
        resp = await client.post("/qq_small_v1/v1/send", headers=small_headers, json={"snd_id": "snd-async", "place_id": "group:100001001", "content": [{"type": "text", "text": "hi"}]})
        assert resp.status_code == 200 and resp.json()["channel_message_id"] == "gw-msg-1"
        state.force_async = False

        # 4. needs_review stops blind resend on retry
        state.force_needs_review = True
        r1 = await client.post("/qq_small_v1/v1/send", headers=small_headers, json={"snd_id": "snd-nr", "place_id": "group:100001001", "content": [{"type": "text", "text": "risky"}]})
        assert r1.status_code == 409
        sent_count_after_first = len(state.sent_requests)
        r2 = await client.post("/qq_small_v1/v1/send", headers=small_headers, json={"snd_id": "snd-nr", "place_id": "group:100001001", "content": [{"type": "text", "text": "risky"}]})
        assert r2.status_code == 409
        assert len(state.sent_requests) == sent_count_after_first, "needs_review must never resend"
        assert adapter.store.list_audit(kind="needs_review")

        # 5. Typing, contact requests, and self-described extensions
        assert (await client.post("/qq_small_v1/v1/accounts/qq-small/conversations/100001001/typing", headers=small_headers, json={"active": True})).status_code == 200
        assert (await client.get("/qq_small_v1/v1/channel/contact-requests", headers=small_headers)).json()["items"][0]["request_id"] == "req-1"
        assert (await client.post("/qq_small_v1/v1/channel/contact-requests/req-1/decision", headers=small_headers, json={"decision": "accept", "expected_version": "v1"})).status_code == 200
        assert (await client.post("/qq_small_v1/v1/channel/actions/qq.essence_list", headers=small_headers, json={"args": {"group_id": "100001001"}})).status_code == 200


async def test_core_tool_dispatch_discovers_and_calls_channel_v1_extensions(ctx, tmp_path):
    state = FakeGatewayState()
    cfg_dir = _write_core_channels(tmp_path)
    app = create_app(
        cfg_dir, tmp_path / "data", "http://core", _make_adapter_cfg(tmp_path),
        gateway_transport=httpx.ASGITransport(app=make_gateway_app(state)),
        run_loop=False,
    )
    ctx.config.current.channels.channels.append(
        Channel(
            id="qq_small_v1",
            endpoint="http://channel-adapter/qq_small_v1",
            token="tok-small",
            seen_from="assistant",
            self_account="qq-small",
            platform="qq",
            role="hybrid",
            adapter_kind="channel_v1",
        )
    )
    prev_http = ctx.http
    node = ctx.nodes.director()
    delivery = Delivery(
        id=new_id("dlv"), trace_id=new_id("bat"), node_id=node.id,
        expect="reply", status="submitted", reply_place="qq_small_v1:100001001", events=[],
    )
    ctx.store.deliveries.put(delivery)

    async def call_tool(name, call_id, arguments):
        return await ctx.tools.invoke(
            node.id,
            ToolInvocation(dlv_id=delivery.id, name=name, arguments=arguments, tool_call_id=call_id),
        )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://channel-adapter") as client,
    ):
        ctx.http = client
        try:
            listed = await call_tool("capability.list", "list-v1", {"query": ""})
            ids = {cap["id"] for cap in listed["capabilities"]}
            assert "qq.essence_list" in ids
            assert "qq.essence_pin" in ids
            assert "channel.contact_requests.list" in ids
            assert "channel.contact_requests.decide" in ids
            assert "channel.attachment.fetch" in ids

            res = await call_tool("capability.call", "call-ext", {
                "capability_id": "qq.essence_list",
                "args": {"group_id": "100001001"},
            })
            assert res["status"] == "ok" and res["data"]["result"]["action"] == "qq.essence_list"

            dec = await call_tool("capability.call", "call-cr", {
                "capability_id": "channel.contact_requests.decide",
                "args": {"request_id": "req-1", "decision": "accept", "expected_version": "v1"},
            })
            assert dec["status"] == "ok" and state.contact_requests["req-1"].state == "accepted"
        finally:
            ctx.http = prev_http


async def test_unprefixed_group_roundtrip_and_send_status_recovery_contract(tmp_path):
    state = FakeGatewayState()
    cfg_dir = _write_core_channels(tmp_path)
    app = create_app(
        cfg_dir, tmp_path / "data", "http://core", _make_adapter_cfg(tmp_path),
        gateway_transport=httpx.ASGITransport(app=make_gateway_app(state)),
        run_loop=False,
    )
    adapter = app.state.adapter
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://channel-adapter") as client,
    ):
        headers = {"Authorization": "Bearer tok-small"}
        # 1. Inbound unprefixed group id persists (kind="group") and outbound preserves kind="group".
        evt = _group_event("10", "e-grp", "qq-small", [{"type": "text", "text": "hello group"}], conv="100001001")
        assert await adapter.handle_event(evt, ack=True)
        resp = await client.post("/qq_small_v1/v1/send", headers=headers, json={
            "snd_id": "snd-grp",
            "place_id": "100001001",
            "content": [{"type": "text", "text": "reply to group"}],
        })
        assert resp.status_code == 200
        assert state.sent_requests[-1][2].conversation_id == "100001001"
        assert state.sent_requests[-1][2].kind == "group"

        # 2. send_status for pending returns retryable 504 (never not_seen).
        pending_receipt = WriteReceipt(idempotency_key="hypo:qq_small_v1:snd-pend", status="pending", task_id="t-pend")
        adapter.store.put_write_receipt("qq_small_v1", "snd-pend", pending_receipt)
        state.tasks["t-pend"] = pending_receipt
        st_pend = await client.get("/qq_small_v1/v1/send/snd-pend", headers=headers)
        assert st_pend.status_code == 504 and st_pend.json()["retryable"] is True

        # 3. send_status for needs_review returns retryable 503 starting with "needs_review:" (never 409 duplicate).
        nr_receipt = WriteReceipt(idempotency_key="hypo:qq_small_v1:snd-nr2", status="needs_review", task_id="t-nr")
        adapter.store.put_write_receipt("qq_small_v1", "snd-nr2", nr_receipt)
        state.tasks["t-nr"] = nr_receipt
        st_nr = await client.get("/qq_small_v1/v1/send/snd-nr2", headers=headers)
        assert st_nr.status_code == 503 and st_nr.json()["retryable"] is True
        assert st_nr.json()["message"].startswith("needs_review:")

        # 4. send_status for failed returns terminal 503 with X-Hypo-Send-Outcome: not_sent.
        fail_receipt = WriteReceipt(
            idempotency_key="hypo:qq_small_v1:snd-fail",
            status="failed",
            error={"code": "unavailable", "message": "upstream rejected", "retryable": False},
        )
        adapter.store.put_write_receipt("qq_small_v1", "snd-fail", fail_receipt)
        st_fail = await client.get("/qq_small_v1/v1/send/snd-fail", headers=headers)
        assert st_fail.status_code == 503 and st_fail.headers["X-Hypo-Send-Outcome"] == "not_sent"
        assert st_fail.json()["retryable"] is False

        # 5. succeeded with message_id=None normalizes to msg-{snd_id}.
        ok_none = WriteReceipt(idempotency_key="hypo:qq_small_v1:snd-nomsg", status="succeeded", message_id=None)
        adapter.store.put_write_receipt("qq_small_v1", "snd-nomsg", ok_none)
        st_ok = await client.get("/qq_small_v1/v1/send/snd-nomsg", headers=headers)
        assert st_ok.status_code == 200 and st_ok.json() == {"state": "sent", "channel_message_id": "msg-snd-nomsg"}
        assert adapter.store.get_write_receipt("qq_small_v1", "snd-nomsg").message_id == "msg-snd-nomsg"


async def test_channel_v1_blocks_link_degrade_sticker_source_and_video():
    from hypo_agent.schema import AdapterContent, LinkCard, SavedStickerSource

    caps_no_card = ChannelCapabilities(send=SendCapabilities(text=True, card=False))
    req = adapter_send_to_channel_request(
        AdapterSend(
            snd_id="s-rich",
            place_id="100001001",
            content=[
                AdapterContent(type="link", link=LinkCard(title="标题", url="https://example.com", description="说明")),
                AdapterContent(type="sticker", source=SavedStickerSource(kind="saved", stickerId="sv-9")),
                AdapterContent(type="file", path="qq/v.mp4", mime="video/mp4", size=123),
            ],
        ),
        capabilities=caps_no_card,
    )
    assert req.blocks[0].type == "text" and "https://example.com" in req.blocks[0].text
    assert req.blocks[1].type == "sticker" and req.blocks[1].source == {"kind": "saved", "stickerId": "sv-9"}
    assert req.blocks[2].type == "video"


async def test_channel_v1_chat_auth_and_attachment_fetch_register_fileref(ctx, tmp_path):
    from hypo_agent.schema import Event

    state = FakeGatewayState()
    cfg_dir = _write_core_channels(tmp_path)
    adapter_cfg = _make_adapter_cfg(tmp_path)
    adapter_cfg.core_files_dir = ctx.store.path / "files"
    app = create_app(
        cfg_dir, tmp_path / "data", "http://core", adapter_cfg,
        gateway_transport=httpx.ASGITransport(app=make_gateway_app(state)),
        run_loop=False,
    )
    ctx.config.current.channels.channels.extend([
        Channel(id="qq_owner_v1", endpoint="http://channel-adapter/qq_owner_v1", token="tok-owner",
                seen_from="owner", self_account="qq-owner", platform="qq", role="observer", adapter_kind="channel_v1"),
        Channel(id="qq_small_v1", endpoint="http://channel-adapter/qq_small_v1", token="tok-small",
                seen_from="assistant", self_account="qq-small", platform="qq", role="hybrid", adapter_kind="channel_v1"),
    ])
    chat = NodeCard(id="nd_chat_v1", kind="chat", name="群聊节点", scope="群聊", places=["qq_small_v1:100001001"])
    ctx.store.nodes.put(chat)
    chat_dlv = Delivery(
        id=new_id("dlv"), trace_id=new_id("bat"), node_id=chat.id,
        expect="reply", status="submitted", reply_place="qq_small_v1:100001001", events=[],
    )
    ctx.store.deliveries.put(chat_dlv)
    ev = Event(
        id=new_id("evt"), kind="message", dedup_key="qq_small_v1:m-att",
        occurred_at=ctx.now(), received_at=ctx.now(), channel_id="qq_small_v1",
        seen_from="assistant", from_self=False, bat_id=chat_dlv.trace_id,
        place=Place(id="100001001", kind="group", title="测试群"),
        sender=None,
        content=[Content(type="text", text="[图片，asset_id=img-1]")],
        metadata={"channel_v1": {"asset_ids": ["img-1"]}},
    )
    ctx.store.events.put(ev)

    prev_http = ctx.http
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://channel-adapter") as client,
    ):
        ctx.http = client
        try:
            # Chat node must be denied contact_requests and write extensions.
            for cap_id, args in (
                ("channel.contact_requests.list", {}),
                ("channel.contact_requests.decide", {"request_id": "req-1", "decision": "accept"}),
                ("qq.essence_pin", {"message_id": "m1"}),
            ):
                with pytest.raises(Exception) as exc:
                    await ctx.tools.invoke(chat.id, ToolInvocation(
                        dlv_id=chat_dlv.id, name="capability.call",
                        arguments={"capability_id": cap_id, "args": args}, tool_call_id=f"deny-{cap_id}",
                    ))
                assert getattr(exc.value, "error", None) and exc.value.error.code == "forbidden"

            # Director write extension must skip observer (qq_owner_v1 comes first!) and strip channel_id.
            director = ctx.nodes.director()
            dir_dlv = Delivery(
                id=new_id("dlv"), trace_id=new_id("bat"), node_id=director.id,
                expect="reply", status="submitted", reply_place="qq_small_v1:100001001", events=[],
            )
            ctx.store.deliveries.put(dir_dlv)
            pin = await ctx.tools.invoke(director.id, ToolInvocation(
                dlv_id=dir_dlv.id, name="capability.call",
                arguments={"capability_id": "qq.essence_pin", "args": {"message_id": "m1"}},
                tool_call_id="pin-ok",
            ))
            assert pin["status"] == "ok" and pin["data"]["channel_id"] == "qq_small_v1"
            assert "channel_id" not in state.extension_calls[-1][2]

            # channel.attachment.fetch registers FileRef into ctx.store.files and returns file_id (via director/manager).
            mgr = NodeCard(id="nd_mgr_v1", kind="manager", name="经理节点", scope="群聊", places=["qq_small_v1:100001001"])
            ctx.store.nodes.put(mgr)
            mgr_dlv = Delivery(
                id=new_id("dlv"), trace_id=chat_dlv.trace_id, node_id=mgr.id,
                expect="reply", status="submitted", reply_place="qq_small_v1:100001001", events=[],
            )
            ctx.store.deliveries.put(mgr_dlv)
            for cap_id, args in (
                ("channel.contact_requests.list", {}),
                ("channel.contact_requests.decide", {"request_id": "req-1", "decision": "accept"}),
                ("qq.essence_pin", {"message_id": "m1"}),
            ):
                with pytest.raises(Exception) as exc:
                    await ctx.tools.invoke(mgr.id, ToolInvocation(
                        dlv_id=mgr_dlv.id, name="capability.call",
                        arguments={"capability_id": cap_id, "args": args}, tool_call_id=f"mgr-deny-{cap_id}",
                    ))
                assert getattr(exc.value, "error", None) and exc.value.error.code == "forbidden"
            fetched = await ctx.tools.invoke(mgr.id, ToolInvocation(
                dlv_id=mgr_dlv.id, name="capability.call",
                arguments={"capability_id": "channel.attachment.fetch", "args": {"asset_id": "img-1", "variant": "original"}},
                tool_call_id="fetch-img",
            ))
            assert fetched["status"] == "ok"
            fid = fetched["data"]["attachments"][0]["file_id"]
            assert ctx.store.files.get(fid) is not None
        finally:
            ctx.http = prev_http


async def test_start_from_latest_anchors_cursor_without_replaying_history(tmp_path):
    state = FakeGatewayState()
    state.events = [
        _group_event("10", "old-1", "qq-small", [{"type": "text", "text": "old 1"}]),
        _group_event("11", "old-2", "qq-small", [{"type": "text", "text": "old 2"}]),
    ]
    cfg_dir = _write_core_channels(tmp_path)
    cfg = _make_adapter_cfg(tmp_path)
    cfg.start_from = "latest"
    app = create_app(
        cfg_dir, tmp_path / "data", "http://core", cfg,
        gateway_transport=httpx.ASGITransport(app=make_gateway_app(state)),
        run_loop=False,
    )
    adapter = app.state.adapter
    async with app.router.lifespan_context(app):
        assert adapter.store.get_cursor("__gateway__") == "11"
        assert adapter.store.pending("qq_small_v1") == []
        assert state.acks[-1] == ("hypo-agent-test", "11")


async def test_retryable_failed_send_replays_with_new_idempotency_key_and_protocol_header(tmp_path):
    state = FakeGatewayState()
    seen_headers: list[str | None] = []
    seen_keys: list[str] = []
    outcomes = iter([
        WriteReceipt(
            idempotency_key="placeholder",
            status="failed",
            error={"code": "unavailable", "message": "temporary upstream error", "retryable": True},
        ),
        WriteReceipt(
            idempotency_key="placeholder",
            status="succeeded",
            message_id="gw-ok-after-retry",
        ),
        WriteReceipt(
            idempotency_key="placeholder",
            status="failed",
            error={"code": "forbidden", "message": "blocked permanently", "retryable": False},
        ),
    ])
    gw = FastAPI()

    @gw.get("/v1/accounts")
    async def list_accounts(proto: str | None = Header(None, alias="X-Hypo-Channel-Protocol")):
        seen_headers.append(proto)
        return AccountsResponse(accounts=list(state.accounts.values())).model_dump(mode="json")

    @gw.get("/v1/accounts/{account_id}/capabilities")
    async def get_caps(account_id: str):
        return ChannelCapabilities(send=SendCapabilities(text=True)).model_dump(mode="json")

    @gw.post("/v1/accounts/{account_id}/messages")
    async def send_msg(
        account_id: str,
        body: SendMessageRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        proto: str | None = Header(None, alias="X-Hypo-Channel-Protocol"),
    ):
        seen_headers.append(proto)
        seen_keys.append(idempotency_key)
        receipt = next(outcomes).model_copy(update={"idempotency_key": idempotency_key})
        return receipt.model_dump(mode="json")

    cfg_dir = _write_core_channels(tmp_path)
    app = create_app(
        cfg_dir, tmp_path / "data", "http://core", _make_adapter_cfg(tmp_path),
        gateway_transport=httpx.ASGITransport(app=gw),
        run_loop=False,
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://channel-adapter") as client,
    ):
        headers = {"Authorization": "Bearer tok-small"}
        # 1. Retryable failed receipt -> POST returns 503 + X-Hypo-Send-Outcome: not_sent, retryable=True
        r1 = await client.post("/qq_small_v1/v1/send", headers=headers, json={
            "snd_id": "snd-r1", "place_id": "100001001", "content": [{"type": "text", "text": "hi"}],
        })
        assert r1.status_code == 503 and r1.headers["X-Hypo-Send-Outcome"] == "not_sent"
        assert r1.json()["retryable"] is True

        # 2. send_status returns not_seen (no not_sent header) so Core can safely replay
        st = await client.get("/qq_small_v1/v1/send/snd-r1", headers=headers)
        assert st.status_code == 200 and st.json()["state"] == "not_seen"
        assert "X-Hypo-Send-Outcome" not in st.headers

        # 3. Re-entering send() increments attempt and uses a fresh Idempotency-Key
        r2 = await client.post("/qq_small_v1/v1/send", headers=headers, json={
            "snd_id": "snd-r1", "place_id": "100001001", "content": [{"type": "text", "text": "hi"}],
        })
        assert r2.status_code == 200 and r2.json()["channel_message_id"] == "gw-ok-after-retry"
        assert seen_keys[0] == "hypo:qq_small_v1:snd-r1"
        assert seen_keys[1] == "hypo:qq_small_v1:snd-r1:a2"

        # 4. Non-retryable failed receipt -> POST returns 503 + X-Hypo-Send-Outcome: not_sent, never resends
        r3 = await client.post("/qq_small_v1/v1/send", headers=headers, json={
            "snd_id": "snd-perm", "place_id": "100001001", "content": [{"type": "text", "text": "no"}],
        })
        assert r3.status_code == 503 and r3.headers["X-Hypo-Send-Outcome"] == "not_sent"
        assert r3.json()["retryable"] is False
        keys_before = len(seen_keys)
        r4 = await client.post("/qq_small_v1/v1/send", headers=headers, json={
            "snd_id": "snd-perm", "place_id": "100001001", "content": [{"type": "text", "text": "no"}],
        })
        assert r4.status_code == 503 and r4.headers["X-Hypo-Send-Outcome"] == "not_sent"
        assert len(seen_keys) == keys_before

        # 5. All gateway HTTP requests carry X-Hypo-Channel-Protocol: 1.0
        assert seen_headers and all(h == "1.0" for h in seen_headers)


async def test_channel_v1_cogroup_asset_fallback_and_observer_contact_list(ctx, tmp_path):
    from hypo_agent.schema import Event

    state = FakeGatewayState()
    cfg_dir = _write_core_channels(tmp_path)
    adapter_cfg = _make_adapter_cfg(tmp_path)
    adapter_cfg.core_files_dir = ctx.store.path / "files"
    app = create_app(
        cfg_dir, tmp_path / "data", "http://core", adapter_cfg,
        gateway_transport=httpx.ASGITransport(app=make_gateway_app(state)),
        run_loop=False,
    )
    ctx.config.current.channels.channels.extend([
        Channel(id="qq_owner_v1", endpoint="http://channel-adapter/qq_owner_v1", token="tok-owner",
                seen_from="owner", self_account="qq-owner", platform="qq", role="observer", adapter_kind="channel_v1"),
        Channel(id="qq_small_v1", endpoint="http://channel-adapter/qq_small_v1", token="tok-small",
                seen_from="assistant", self_account="qq-small", platform="qq", role="hybrid", adapter_kind="channel_v1"),
    ])
    mgr = NodeCard(id="nd_mgr_cg", kind="manager", name="经理", scope="群", places=["qq_small_v1:100001001"])
    ctx.store.nodes.put(mgr)
    mgr_dlv = Delivery(
        id=new_id("dlv"), trace_id=new_id("bat"), node_id=mgr.id,
        expect="reply", status="submitted", reply_place="qq_small_v1:100001001", events=[],
    )
    ctx.store.deliveries.put(mgr_dlv)
    # Persist actor event FIRST, then observer event with the same asset_id LATER (higher rowid).
    ev_actor = Event(
        id=new_id("evt"), kind="message", dedup_key="qq_small_v1:m-cg",
        occurred_at=ctx.now(), received_at=ctx.now(), channel_id="qq_small_v1",
        seen_from="assistant", from_self=False, bat_id=mgr_dlv.trace_id,
        place=Place(id="100001001", kind="group", title="共群"),
        sender=None,
        content=[Content(type="text", text="[图片]")],
        metadata={"channel_v1": {"asset_ids": ["img-1"]}},
    )
    ev_obs = Event(
        id=new_id("evt"), kind="message", dedup_key="qq_owner_v1:m-cg-obs",
        occurred_at=ctx.now(), received_at=ctx.now(), channel_id="qq_owner_v1",
        seen_from="owner", from_self=False, bat_id=new_id("bat"),
        place=Place(id="100001001", kind="group", title="共群"),
        sender=None,
        content=[Content(type="text", text="[图片]")],
        metadata={"channel_v1": {"asset_ids": ["img-1"]}},
    )
    ctx.store.events.put(ev_actor)
    ctx.store.events.put(ev_obs)

    prev_http = ctx.http
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://channel-adapter") as client,
    ):
        ctx.http = client
        try:
            # 1. Manager sees only actor event; must skip newer observer event and succeed.
            fetched = await ctx.tools.invoke(mgr.id, ToolInvocation(
                dlv_id=mgr_dlv.id, name="capability.call",
                arguments={"capability_id": "channel.attachment.fetch", "args": {"asset_id": "img-1", "variant": "original"}},
                tool_call_id="cg-fetch",
            ))
            assert fetched["status"] == "ok" and fetched["data"]["channel_id"] == "qq_small_v1"
            assert fetched["data"]["attachments"][0]["file_id"].startswith("fil_")

            # 2. Primary director can list contact requests on read-only observer channel.
            director = ctx.nodes.director()
            dir_dlv = Delivery(
                id=new_id("dlv"), trace_id=new_id("bat"), node_id=director.id,
                expect="reply", status="submitted", reply_place="qq_small_v1:100001001", events=[],
            )
            ctx.store.deliveries.put(dir_dlv)
            listed = await ctx.tools.invoke(director.id, ToolInvocation(
                dlv_id=dir_dlv.id, name="capability.call",
                arguments={"capability_id": "channel.contact_requests.list", "args": {"channel_id": "qq_owner_v1"}},
                tool_call_id="obs-cr-list",
            ))
            assert listed["status"] == "ok" and listed["data"]["channel_id"] == "qq_owner_v1"
            assert listed["data"]["items"][0]["request_id"] == "req-1"
        finally:
            ctx.http = prev_http


@pytest.mark.asyncio
async def test_channel_health_detail_unknown_and_long_lived_freshness(tmp_path):
    state = FakeGatewayState()
    cfg_dir = _write_core_channels(tmp_path)
    adapter_cfg = _make_adapter_cfg(tmp_path)
    adapter_cfg.health_stale_s = 30.0
    app = create_app(
        cfg_dir, tmp_path / "data", "http://core", adapter_cfg,
        gateway_transport=httpx.ASGITransport(app=make_gateway_app(state)),
        run_loop=False,
    )
    adapter = app.state.adapter
    try:
        # 1) Before any account metadata is loaded (startup failure), health_detail reports ok=False, status='unknown'.
        unloaded = await adapter.health_detail("qq_small_v1")
        assert unloaded["ok"] is False and unloaded["status"] == "unknown"

        # 2) Load live account metadata -> healthy.
        await adapter.refresh_metadata()
        loaded = await adapter.health_detail("qq_small_v1")
        assert loaded["ok"] is True and loaded["status"] == "live"

        # 3) Simulate 95s idle with no account.status event: without refresh it expires -> ok=False.
        adapter.account_seen_at["qq-small"] -= 95.0
        expired = await adapter.health_detail("qq_small_v1")
        assert expired["ok"] is False and expired["status"] == "live"

        # 4) Successful catchup poll refreshes liveness timestamp for already-loaded accounts.
        await adapter.catchup_once()
        polled = await adapter.health_detail("qq_small_v1")
        assert polled["ok"] is True and polled["status"] == "live"

        # 5) Simulate another 95s idle followed by SSE heartbeat callback -> still healthy.
        adapter.account_seen_at["qq-small"] -= 95.0
        assert (await adapter.health_detail("qq_small_v1"))["ok"] is False
        adapter._touch_accounts_seen()
        assert (await adapter.health_detail("qq_small_v1"))["ok"] is True

        # 6) Simulate 95s idle followed by lightweight refresh_accounts() -> still healthy.
        adapter.account_seen_at["qq-small"] -= 95.0
        assert (await adapter.health_detail("qq_small_v1"))["ok"] is False
        assert await adapter.refresh_accounts() is True
        assert (await adapter.health_detail("qq_small_v1"))["ok"] is True

        # 7) When upstream reports offline, refresh_accounts reflects it immediately.
        state.accounts["qq-small"] = state.accounts["qq-small"].model_copy(update={"status": "offline"})
        assert await adapter.refresh_accounts() is True
        offline = await adapter.health_detail("qq_small_v1")
        assert offline["ok"] is False and offline["status"] == "offline"

        # 8) When a formerly live account disappears from list_accounts(), refresh_accounts evicts it,
        #    and neither empty catchup polls nor SSE heartbeats can revive it to healthy.
        state.accounts["qq-small"] = state.accounts["qq-small"].model_copy(update={"status": "live"})
        assert await adapter.refresh_accounts() is True
        assert (await adapter.health_detail("qq_small_v1"))["ok"] is True
        del state.accounts["qq-small"]
        assert await adapter.refresh_accounts() is True
        missing = await adapter.health_detail("qq_small_v1")
        assert missing["ok"] is False and missing["status"] == "unknown"
        assert adapter._is_channel_healthy("qq_small_v1") is False
        await adapter.catchup_once()
        adapter._touch_accounts_seen()
        after_heartbeat = await adapter.health_detail("qq_small_v1")
        assert after_heartbeat["ok"] is False and after_heartbeat["status"] == "unknown"
        assert adapter._is_channel_healthy("qq_small_v1") is False
    finally:
        await adapter.aclose()
