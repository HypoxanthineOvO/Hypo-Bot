"""Reusable HTTP + SSE conformance suite for Hypo-Channel v1 gateways.

Any gateway (Hypo-QQ, Hypo-WeChat, Hypo-Feishu, or an in-memory fake) can pass an
``httpx.AsyncClient`` (including ``httpx.ASGITransport``) to ``run_conformance``.
"""
from __future__ import annotations

import json
import struct
import uuid
import zlib
from typing import Any

import httpx

from hypo_agent.schema.channel_v1 import (
    PROTOCOL_VERSION,
    AccountsResponse,
    AssetMeta,
    ChannelCapabilities,
    ChannelEvent,
    ContactRequestDecision,
    ContactRequestsPage,
    ConversationsPage,
    EventsPage,
    ExtensionActionRequest,
    ExtensionBlock,
    ForwardBlock,
    ForwardItem,
    GapError,
    MarkdownBlock,
    MentionBlock,
    ReplyBlock,
    ResolveTargetRequest,
    ResolveTargetResponse,
    SendMessageRequest,
    StickerBlock,
    TextBlock,
    TypingRequest,
    WriteReceipt,
)


def _key(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


def _png_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def make_test_png(width: int, height: int, color: tuple[int, int, int] = (64, 128, 255)) -> bytes:
    """Create a valid RGB PNG using only the Python standard library."""
    def chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    raw_row = b"\x00" + bytes(color) * width
    raw = raw_row * height
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


async def check_accounts_and_capabilities(
    client: httpx.AsyncClient,
    actor_account: str,
    observer_account: str | None = None,
) -> tuple[AccountsResponse, ChannelCapabilities]:
    resp = await client.get("/v1/accounts")
    assert resp.status_code == 200, f"GET /v1/accounts returned {resp.status_code}: {resp.text}"
    accounts = AccountsResponse.model_validate(resp.json())
    by_id = {account.account_id: account for account in accounts.accounts}
    assert actor_account in by_id, f"actor account {actor_account!r} missing from /v1/accounts"
    assert by_id[actor_account].role in ("actor", "hybrid")

    cap_resp = await client.get(f"/v1/accounts/{actor_account}/capabilities")
    assert cap_resp.status_code == 200, f"GET capabilities failed: {cap_resp.status_code}"
    caps = ChannelCapabilities.model_validate(cap_resp.json())
    assert not caps.read_only, "actor/hybrid account must not declare read_only=True"

    if observer_account is not None:
        assert observer_account in by_id, f"observer account {observer_account!r} missing"
        assert by_id[observer_account].role == "observer"
        obs_caps_resp = await client.get(f"/v1/accounts/{observer_account}/capabilities")
        assert obs_caps_resp.status_code == 200
        obs_caps = ChannelCapabilities.model_validate(obs_caps_resp.json())
        assert obs_caps.read_only is True, "observer account must declare read_only=True"
    return accounts, caps


async def check_conversations_and_resolve(
    client: httpx.AsyncClient,
    account: str,
    query: str,
) -> tuple[ConversationsPage, ResolveTargetResponse]:
    conv_resp = await client.get(f"/v1/accounts/{account}/conversations", params={"query": query})
    assert conv_resp.status_code == 200, f"GET conversations failed: {conv_resp.status_code}"
    page = ConversationsPage.model_validate(conv_resp.json())
    assert page.items, f"expected at least one conversation matching {query!r}"

    resolve_req = ResolveTargetRequest(query=query)
    res_resp = await client.post(
        f"/v1/accounts/{account}/resolve-target",
        json=resolve_req.model_dump(mode="json"),
    )
    assert res_resp.status_code == 200, f"POST resolve-target failed: {res_resp.status_code}"
    resolved = ResolveTargetResponse.model_validate(res_resp.json())
    assert resolved.status in ("matched", "ambiguous")
    if resolved.status == "matched":
        assert resolved.address is not None
    else:
        assert resolved.candidates
    return page, resolved


async def check_symmetric_blocks_send(
    client: httpx.AsyncClient,
    account: str,
    conversation_id: str,
    kind: str = "group",
) -> WriteReceipt:
    blocks = [
        TextBlock(text="hello hypo-channel"),
        MarkdownBlock(markdown="**bold**"),
        MentionBlock(scope="all"),
        ReplyBlock(message_id="msg-origin-1", preview_text="prev", sender_name="Alice"),
        StickerBlock(sticker_id="stk-1", label="wave"),
        ForwardBlock(
            title="Nested",
            total_count=1,
            truncated=False,
            items=[ForwardItem(sender_name="Bob", blocks=[TextBlock(text="inside")])],
        ),
        ExtensionBlock(namespace="demo", kind="meta", data={"custom": True}),
    ]
    req = SendMessageRequest(
        conversation_id=conversation_id,
        kind=kind,
        blocks=blocks,
        wait_ms=3000,
    )
    idem_key = _key("send-blocks")
    resp = await client.post(
        f"/v1/accounts/{account}/messages",
        headers={"Idempotency-Key": idem_key},
        json=req.model_dump(mode="json"),
    )
    assert resp.status_code == 200, f"POST messages failed: {resp.status_code}: {resp.text}"
    receipt = WriteReceipt.model_validate(resp.json())
    assert receipt.idempotency_key == idem_key
    assert receipt.status == "succeeded"
    assert receipt.message_id
    return receipt


async def check_idempotency_and_async_wait(
    client: httpx.AsyncClient,
    account: str,
    conversation_id: str,
    kind: str = "group",
) -> None:
    req = SendMessageRequest(
        conversation_id=conversation_id,
        kind=kind,
        blocks=[TextBlock(text="idempotent message")],
        wait_ms=3000,
    )
    idem_key = _key("idem")
    first = await client.post(
        f"/v1/accounts/{account}/messages",
        headers={"Idempotency-Key": idem_key},
        json=req.model_dump(mode="json"),
    )
    second = await client.post(
        f"/v1/accounts/{account}/messages",
        headers={"Idempotency-Key": idem_key},
        json=req.model_dump(mode="json"),
    )
    assert first.status_code == 200 and second.status_code == 200
    r1 = WriteReceipt.model_validate(first.json())
    r2 = WriteReceipt.model_validate(second.json())
    assert r1.message_id == r2.message_id and r1.idempotency_key == r2.idempotency_key

    # wait_ms=0 forces async 202 receipt contract
    async_key = _key("async")
    async_req = SendMessageRequest(
        conversation_id=conversation_id,
        kind=kind,
        blocks=[TextBlock(text="slow op")],
        wait_ms=0,
    )
    pending_resp = await client.post(
        f"/v1/accounts/{account}/messages",
        headers={"Idempotency-Key": async_key},
        json=async_req.model_dump(mode="json"),
    )
    assert pending_resp.status_code == 202, f"expected 202 for wait_ms=0, got {pending_resp.status_code}"
    pending = WriteReceipt.model_validate(pending_resp.json())
    assert pending.status == "pending" and pending.task_id

    task_resp = await client.get(f"/v1/accounts/{account}/tasks/{pending.task_id}")
    assert task_resp.status_code == 200
    done = WriteReceipt.model_validate(task_resp.json())
    assert done.idempotency_key == async_key and done.status in ("succeeded", "pending")


async def check_asset_preview_and_original(
    client: httpx.AsyncClient,
    account: str,
    asset_id: str,
) -> AssetMeta:
    meta_resp = await client.get(f"/v1/accounts/{account}/assets/{asset_id}")
    assert meta_resp.status_code == 200, f"GET asset meta failed: {meta_resp.status_code}"
    meta = AssetMeta.model_validate(meta_resp.json())
    assert meta.original_width and meta.original_height
    assert meta.preview_width and meta.preview_height
    assert meta.original_available is True

    # Strictly proportional scaling (no cropping)
    orig_ratio = meta.original_width / meta.original_height
    prev_ratio = meta.preview_width / meta.preview_height
    assert abs(orig_ratio - prev_ratio) / orig_ratio <= 0.02, (
        f"preview aspect ratio {prev_ratio:.4f} drifted from original {orig_ratio:.4f}"
    )

    prev_resp = await client.get(
        f"/v1/accounts/{account}/assets/{asset_id}/content",
        params={"variant": "preview"},
    )
    assert prev_resp.status_code == 200 and prev_resp.content
    orig_resp = await client.get(
        f"/v1/accounts/{account}/assets/{asset_id}/content",
        params={"variant": "original"},
    )
    assert orig_resp.status_code == 200 and orig_resp.content

    if dims := _png_dimensions(orig_resp.content):
        assert dims == (meta.original_width, meta.original_height)
    if pdims := _png_dimensions(prev_resp.content):
        assert pdims == (meta.preview_width, meta.preview_height)
    return meta


async def check_events_sse_ack_and_gap(
    client: httpx.AsyncClient,
    consumer: str = "conformance",
    gap_cursor: str = "0",
) -> None:
    # Gap check (410)
    gap_resp = await client.get("/v1/events", params={"after": gap_cursor})
    assert gap_resp.status_code == 410, f"expected 410 gap for expired cursor, got {gap_resp.status_code}"
    gap = GapError.model_validate(gap_resp.json())
    assert gap.code == "gap"

    # Incremental catchup
    page_resp = await client.get("/v1/events")
    assert page_resp.status_code == 200
    page = EventsPage.model_validate(page_resp.json())
    assert page.events, "expected at least one event in catchup page"

    # ACK
    last_cursor = page.next_cursor or page.events[-1].cursor
    ack_resp = await client.post(
        f"/v1/consumers/{consumer}/ack",
        json={"cursor": last_cursor},
    )
    assert ack_resp.status_code == 200, f"POST ack failed: {ack_resp.status_code}"

    # SSE stream check
    received: list[ChannelEvent] = []
    async with client.stream("GET", "/v1/events/stream") as stream:
        assert stream.status_code == 200
        ctype = stream.headers.get("content-type", "")
        assert "text/event-stream" in ctype, f"expected text/event-stream, got {ctype!r}"
        data_lines: list[str] = []
        async for line in stream.aiter_lines():
            if line.startswith("data:"):
                data_lines.append(line.removeprefix("data:").strip())
            elif line == "" and data_lines:
                payload = json.loads("\n".join(data_lines))
                received.append(ChannelEvent.model_validate(payload))
                data_lines.clear()
                break
    assert received, "SSE stream did not emit any valid ChannelEvent frame"


async def check_typing(
    client: httpx.AsyncClient,
    account: str,
    conversation_id: str,
) -> WriteReceipt:
    req = TypingRequest(active=True, mode="typing", wait_ms=2000)
    resp = await client.post(
        f"/v1/accounts/{account}/conversations/{conversation_id}/typing",
        headers={"Idempotency-Key": _key("typing")},
        json=req.model_dump(mode="json"),
    )
    assert resp.status_code == 200, f"POST typing failed: {resp.status_code}"
    return WriteReceipt.model_validate(resp.json())


async def check_contact_requests(
    client: httpx.AsyncClient,
    account: str,
    request_id: str | None = None,
) -> None:
    list_resp = await client.get(f"/v1/accounts/{account}/contact-requests")
    assert list_resp.status_code == 200, f"GET contact-requests failed: {list_resp.status_code}"
    page = ContactRequestsPage.model_validate(list_resp.json())
    target = next((item for item in page.items if request_id is None or item.request_id == request_id), None)
    assert target is not None, "no matching contact request found"

    decision = ContactRequestDecision(decision="accept", expected_version=target.version)
    resp = await client.post(
        f"/v1/accounts/{account}/contact-requests/{target.request_id}/decision",
        headers={"Idempotency-Key": _key("contact-req")},
        json=decision.model_dump(mode="json"),
    )
    assert resp.status_code == 200, f"POST contact request decision failed: {resp.status_code}"
    receipt = WriteReceipt.model_validate(resp.json())
    assert receipt.status == "succeeded"


async def check_extension_action(
    client: httpx.AsyncClient,
    account: str,
    action: str,
    args: dict[str, Any] | None = None,
) -> WriteReceipt:
    caps_resp = await client.get(f"/v1/accounts/{account}/capabilities")
    caps = ChannelCapabilities.model_validate(caps_resp.json())
    assert any(spec.name == action for spec in caps.extensions), (
        f"extension action {action!r} is not self-described in capabilities.extensions"
    )
    req = ExtensionActionRequest(args=args or {}, wait_ms=3000)
    resp = await client.post(
        f"/v1/accounts/{account}/actions/{action}",
        headers={"Idempotency-Key": _key("ext")},
        json=req.model_dump(mode="json"),
    )
    assert resp.status_code == 200, f"POST extension action failed: {resp.status_code}"
    receipt = WriteReceipt.model_validate(resp.json())
    assert receipt.status == "succeeded"
    return receipt


async def check_observer_read_only(
    client: httpx.AsyncClient,
    observer_account: str,
    conversation_id: str,
    *,
    contact_request_id: str = "req-1",
    extension_action: str | None = "demo.ping",
    extension_is_write: bool = True,
) -> None:
    checks = [
        client.post(
            f"/v1/accounts/{observer_account}/messages",
            headers={"Idempotency-Key": _key("obs-msg")},
            json=SendMessageRequest(
                conversation_id=conversation_id,
                blocks=[TextBlock(text="must be blocked")],
            ).model_dump(mode="json"),
        ),
        client.post(
            f"/v1/accounts/{observer_account}/conversations/{conversation_id}/typing",
            headers={"Idempotency-Key": _key("obs-typing")},
            json=TypingRequest(active=True).model_dump(mode="json"),
        ),
        client.post(
            f"/v1/accounts/{observer_account}/contact-requests/{contact_request_id}/decision",
            headers={"Idempotency-Key": _key("obs-cr")},
            json=ContactRequestDecision(decision="accept").model_dump(mode="json"),
        ),
    ]
    if extension_action and extension_is_write:
        checks.append(
            client.post(
                f"/v1/accounts/{observer_account}/actions/{extension_action}",
                headers={"Idempotency-Key": _key("obs-ext")},
                json=ExtensionActionRequest(args={}).model_dump(mode="json"),
            )
        )
    for coro in checks:
        resp = await coro
        assert resp.status_code == 403, (
            f"observer account write endpoint {resp.request.method} {resp.request.url.path} "
            f"returned {resp.status_code}, expected 403"
        )


async def run_conformance(
    client: httpx.AsyncClient,
    *,
    actor_account: str,
    observer_account: str | None = None,
    conversation_id: str,
    conversation_kind: str = "group",
    target_query: str | None = None,
    asset_id: str | None = None,
    extension_action: str | None = None,
    extension_args: dict[str, Any] | None = None,
    contact_request_id: str | None = None,
    gap_cursor: str = "0",
    consumer: str = "conformance",
) -> dict[str, bool]:
    client.headers.setdefault("X-Hypo-Channel-Protocol", PROTOCOL_VERSION)
    results: dict[str, bool] = {}
    _, caps = await check_accounts_and_capabilities(client, actor_account, observer_account)
    results["accounts_and_capabilities"] = True

    if target_query:
        await check_conversations_and_resolve(client, actor_account, target_query)
        results["conversations_and_resolve"] = True

    await check_symmetric_blocks_send(client, actor_account, conversation_id, conversation_kind)
    results["symmetric_blocks_send"] = True

    await check_idempotency_and_async_wait(client, actor_account, conversation_id, conversation_kind)
    results["idempotency_and_async_wait"] = True

    if asset_id:
        await check_asset_preview_and_original(client, actor_account, asset_id)
        results["asset_preview_and_original"] = True

    await check_events_sse_ack_and_gap(client, consumer=consumer, gap_cursor=gap_cursor)
    results["events_sse_ack_and_gap"] = True

    if caps.presence.typing_indicator:
        await check_typing(client, actor_account, conversation_id)
        results["typing"] = True

    if caps.contacts.manage_requests and contact_request_id is not None:
        await check_contact_requests(client, actor_account, contact_request_id)
        results["contact_requests"] = True

    if extension_action:
        await check_extension_action(client, actor_account, extension_action, extension_args)
        results["extension_action"] = True

    if observer_account is not None:
        ext_spec = next((spec for spec in caps.extensions if spec.name == extension_action), None) if extension_action else None
        write_ext = (ext_spec.name, True) if (ext_spec is not None and ext_spec.effect == "write") else (
            next(((spec.name, True) for spec in caps.extensions if spec.effect == "write"), (None, False))
        )
        await check_observer_read_only(
            client,
            observer_account,
            conversation_id,
            contact_request_id=contact_request_id or "req-1",
            extension_action=write_ext[0],
            extension_is_write=write_ext[1],
        )
        results["observer_read_only"] = True

    return results
