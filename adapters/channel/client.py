"""Async HTTP + SSE client for Hypo-Channel v1 gateways."""
from __future__ import annotations

import json
from typing import AsyncIterator, Callable
from urllib.parse import quote

import httpx

from adapters.kit.media import media_type, save_response_media
from hypo_agent.schema.channel_v1 import (
    PROTOCOL_VERSION,
    AckRequest,
    AccountsResponse,
    AssetMeta,
    ChannelCapabilities,
    ChannelEvent,
    ContactRequestDecision,
    ContactRequestsPage,
    ConversationsPage,
    EventsPage,
    ExtensionActionRequest,
    GapError,
    ResolveTargetRequest,
    ResolveTargetResponse,
    SendMessageRequest,
    TypingRequest,
    WriteReceipt,
)


class ChannelGatewayError(RuntimeError):
    def __init__(self, status_code: int, message: str, *, code: str = "unavailable", retryable: bool = False):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.retryable = retryable


class ChannelGatewayClient:
    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        timeout_s: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.token = token
        headers = {"X-Hypo-Channel-Protocol": PROTOCOL_VERSION}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self.http = httpx.AsyncClient(
            base_url=self.base_url,
            headers=headers,
            timeout=timeout_s,
            transport=transport,
            trust_env=False,
        )

    async def aclose(self) -> None:
        await self.http.aclose()

    def _raise_for_status(self, response: httpx.Response, *, context: str) -> None:
        if response.is_success:
            return
        code = {400: "invalid_request", 401: "unauthorized", 403: "forbidden", 404: "not_found", 409: "duplicate"}.get(
            response.status_code, "unavailable"
        )
        retryable = response.status_code >= 500 or response.status_code in (429, 408)
        detail = response.text[:200]
        try:
            payload = response.json()
            if isinstance(payload, dict):
                detail = str(payload.get("message") or payload.get("detail") or detail)
                if isinstance(payload.get("code"), str):
                    code = payload["code"]
        except ValueError:
            pass
        raise ChannelGatewayError(response.status_code, f"{context}: {detail}", code=code, retryable=retryable)

    async def list_accounts(self) -> AccountsResponse:
        resp = await self.http.get("/v1/accounts")
        self._raise_for_status(resp, context="GET /v1/accounts")
        return AccountsResponse.model_validate(resp.json())

    async def get_capabilities(self, account_id: str) -> ChannelCapabilities:
        resp = await self.http.get(f"/v1/accounts/{quote(account_id, safe='')}/capabilities")
        self._raise_for_status(resp, context="GET capabilities")
        return ChannelCapabilities.model_validate(resp.json())

    async def list_conversations(
        self, account_id: str, *, query: str = "", cursor: str | None = None, limit: int = 50
    ) -> ConversationsPage:
        params: dict[str, str | int] = {"limit": limit}
        if query:
            params["query"] = query
        if cursor:
            params["cursor"] = cursor
        resp = await self.http.get(f"/v1/accounts/{quote(account_id, safe='')}/conversations", params=params)
        self._raise_for_status(resp, context="GET conversations")
        return ConversationsPage.model_validate(resp.json())

    async def resolve_target(self, account_id: str, req: ResolveTargetRequest) -> ResolveTargetResponse:
        resp = await self.http.post(
            f"/v1/accounts/{quote(account_id, safe='')}/resolve-target",
            json=req.model_dump(mode="json"),
        )
        self._raise_for_status(resp, context="POST resolve-target")
        return ResolveTargetResponse.model_validate(resp.json())

    async def list_events(self, *, after: str | None = None, limit: int = 200) -> tuple[EventsPage | None, GapError | None]:
        params: dict[str, str | int] = {"limit": limit}
        if after is not None:
            params["after"] = after
        resp = await self.http.get("/v1/events", params=params)
        if resp.status_code == 410:
            return None, GapError.model_validate(resp.json())
        self._raise_for_status(resp, context="GET /v1/events")
        return EventsPage.model_validate(resp.json()), None

    async def stream_events(
        self,
        *,
        after: str | None = None,
        on_heartbeat: Callable[[], None] | None = None,
    ) -> AsyncIterator[tuple[ChannelEvent | None, GapError | None]]:
        params = {"after": after} if after is not None else None
        async with self.http.stream("GET", "/v1/events/stream", params=params, timeout=None) as stream:
            if stream.status_code == 410:
                body = await stream.aread()
                yield None, GapError.model_validate_json(body)
                return
            if not stream.is_success:
                body = await stream.aread()
                raise ChannelGatewayError(
                    stream.status_code,
                    f"GET /v1/events/stream: {body.decode('utf-8', errors='replace')[:200]}",
                    retryable=stream.status_code >= 500,
                )
            data_lines: list[str] = []
            async for line in stream.aiter_lines():
                if line.startswith(":"):
                    if on_heartbeat is not None:
                        on_heartbeat()
                    continue
                if line.startswith("data:"):
                    data_lines.append(line.removeprefix("data:").lstrip())
                elif line == "" and data_lines:
                    if on_heartbeat is not None:
                        on_heartbeat()
                    payload = json.loads("\n".join(data_lines))
                    data_lines.clear()
                    yield ChannelEvent.model_validate(payload), None
            if data_lines:
                if on_heartbeat is not None:
                    on_heartbeat()
                payload = json.loads("\n".join(data_lines))
                yield ChannelEvent.model_validate(payload), None

    async def ack(self, consumer: str, cursor: str) -> None:
        resp = await self.http.post(
            f"/v1/consumers/{quote(consumer, safe='')}/ack",
            json=AckRequest(cursor=cursor).model_dump(mode="json"),
        )
        self._raise_for_status(resp, context="POST ack")

    async def send_message(self, account_id: str, req: SendMessageRequest, idempotency_key: str) -> tuple[int, WriteReceipt]:
        resp = await self.http.post(
            f"/v1/accounts/{quote(account_id, safe='')}/messages",
            headers={"Idempotency-Key": idempotency_key},
            json=req.model_dump(mode="json"),
        )
        if resp.status_code not in (200, 202):
            self._raise_for_status(resp, context="POST messages")
        return resp.status_code, WriteReceipt.model_validate(resp.json())

    async def get_task(self, account_id: str, task_id: str) -> WriteReceipt:
        resp = await self.http.get(
            f"/v1/accounts/{quote(account_id, safe='')}/tasks/{quote(task_id, safe='')}",
        )
        self._raise_for_status(resp, context="GET task")
        return WriteReceipt.model_validate(resp.json())

    async def get_asset_meta(self, account_id: str, asset_id: str) -> AssetMeta:
        resp = await self.http.get(
            f"/v1/accounts/{quote(account_id, safe='')}/assets/{quote(asset_id, safe='')}",
        )
        self._raise_for_status(resp, context="GET asset meta")
        return AssetMeta.model_validate(resp.json())

    async def download_asset(
        self,
        account_id: str,
        asset_id: str,
        *,
        variant: str,
        core_files_dir,
        channel_id: str,
        max_bytes: int,
        name_hint: str | None = None,
        kind_hint: str = "file",
    ):
        url = f"/v1/accounts/{quote(account_id, safe='')}/assets/{quote(asset_id, safe='')}/content"
        async with self.http.stream("GET", url, params={"variant": variant}) as resp:
            self._raise_for_status(resp, context="GET asset content")

            def describe(_head: bytes, content_type_header: str | None):
                mime = media_type(content_type_header) or "application/octet-stream"
                name = name_hint or f"{asset_id}"
                if mime.startswith("image/") or kind_hint in ("image", "sticker"):
                    kind = "image"
                elif mime.startswith("audio/") or kind_hint == "audio":
                    kind = "voice"
                else:
                    kind = "file"
                return name, mime, kind

            return await save_response_media(
                resp,
                max_bytes,
                core_files_dir,
                channel_id,
                describe,
                identity=f"{channel_id}:{asset_id}:{variant}",
            )

    async def send_typing(self, account_id: str, conversation_id: str, req: TypingRequest, idempotency_key: str) -> WriteReceipt:
        resp = await self.http.post(
            f"/v1/accounts/{quote(account_id, safe='')}/conversations/{quote(conversation_id, safe='')}/typing",
            headers={"Idempotency-Key": idempotency_key},
            json=req.model_dump(mode="json"),
        )
        if resp.status_code not in (200, 202):
            self._raise_for_status(resp, context="POST typing")
        return WriteReceipt.model_validate(resp.json())

    async def list_contact_requests(self, account_id: str) -> ContactRequestsPage:
        resp = await self.http.get(f"/v1/accounts/{quote(account_id, safe='')}/contact-requests")
        self._raise_for_status(resp, context="GET contact-requests")
        return ContactRequestsPage.model_validate(resp.json())

    async def decide_contact_request(
        self, account_id: str, request_id: str, req: ContactRequestDecision, idempotency_key: str
    ) -> WriteReceipt:
        resp = await self.http.post(
            f"/v1/accounts/{quote(account_id, safe='')}/contact-requests/{quote(request_id, safe='')}/decision",
            headers={"Idempotency-Key": idempotency_key},
            json=req.model_dump(mode="json"),
        )
        if resp.status_code not in (200, 202):
            self._raise_for_status(resp, context="POST contact-request decision")
        return WriteReceipt.model_validate(resp.json())

    async def call_extension(
        self, account_id: str, action: str, req: ExtensionActionRequest, idempotency_key: str
    ) -> WriteReceipt:
        resp = await self.http.post(
            f"/v1/accounts/{quote(account_id, safe='')}/actions/{quote(action, safe='.')}",
            headers={"Idempotency-Key": idempotency_key},
            json=req.model_dump(mode="json"),
        )
        if resp.status_code not in (200, 202):
            self._raise_for_status(resp, context="POST extension action")
        return WriteReceipt.model_validate(resp.json())

    async def get_forward(self, account_id: str, forward_id: str) -> dict:
        resp = await self.http.get(
            f"/v1/accounts/{quote(account_id, safe='')}/forwards/{quote(forward_id, safe='')}",
        )
        self._raise_for_status(resp, context="GET forward")
        return resp.json()
