"""Generic Hypo-Channel v1 adapter service.

Handles:
- SSE live event streaming with cursor persistence and ACK-after-persist
- Exponential backoff reconnection and automatic cursor catchup
- ``410 gap`` safe resync with persistent audit logging
- Fallback to incremental cursor polling when SSE is unavailable or disabled
- Symmetric ``blocks`` conversion and persistent pending-attachment retries
- Dual-account coexistence (observer/actor/hybrid sharing ``(platform, conversation_id)``)
- Hard observer read-only locks across all write operations
- Outbound ``Idempotency-Key`` + ``wait_ms`` + ``202`` polling + ``needs_review`` stop-resend
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from typing import Any
import uuid

import httpx

from adapters.kit import EventPusher, protocol
from hypo_agent.config.loader import load_channels
from hypo_agent.inbox.attachments import AttachmentBatch, AttachmentResult
from hypo_agent.schema import (
    AdapterCapabilities,
    AdapterSend,
    AgentError,
    Health,
    OutboxMessage,
    Place,
    RawContent,
    RawEvent,
    SendStatus,
    Sender,
    now,
)
from hypo_agent.schema.channel_v1 import (
    ChannelAccount,
    ChannelCapabilities,
    ChannelEvent,
    ContactRequestDecision,
    ExtensionActionRequest,
    GapError,
    ResolveTargetRequest,
    TypingRequest,
    WriteReceipt,
)

from .blocks import (
    adapter_send_to_channel_request,
    channel_event_to_raw_event,
    collect_asset_ids,
    extract_event_blocks,
    infer_conversation_target,
)
from .client import ChannelGatewayClient, ChannelGatewayError
from .config import ChannelAdapterConfig, ChannelBindingConfig, load_channel_config, resolve_gateway_token
from .store import ChannelStore

log = logging.getLogger(__name__)
GLOBAL_CURSOR_SCOPE = "__gateway__"


class ConfirmedSendFailed(AgentError):
    """Terminal send failure confirmed by upstream gateway (no replay)."""


def _to_adapter_capabilities(binding: ChannelBindingConfig, caps: ChannelCapabilities | None, account: ChannelAccount | None) -> AdapterCapabilities:
    read_only = (
        binding.role == "observer"
        or (account is not None and account.role == "observer")
        or (caps is not None and caps.read_only)
        or not binding.allow_send
    )
    if caps is None:
        return AdapterCapabilities(
            can_send=not read_only,
            can_send_file=not read_only and binding.allow_send_files,
            can_send_voice=False,
            can_send_sticker=False,
            read_only=read_only,
            adapter_kind="channel_v1",
            supports_refetch=True,
            supports_typing=False,
            supports_contact_requests=False,
            extensions=[],
        )
    return AdapterCapabilities(
        can_send=not read_only and caps.send.text,
        can_send_file=not read_only and binding.allow_send_files and (caps.send.file or caps.send.image),
        can_send_voice=not read_only and caps.send.audio,
        can_send_sticker=not read_only and caps.send.sticker,
        read_only=read_only,
        max_text_len=caps.max_text_len,
        supports_topics=caps.message.thread_reply,
        reports_members=caps.group.members,
        render_markdown_plain=not caps.send.markdown,
        adapter_kind="channel_v1",
        supports_refetch=True,
        supports_typing=not read_only and caps.presence.typing_indicator,
        supports_contact_requests=not read_only and caps.contacts.manage_requests,
        extensions=[spec.name for spec in caps.extensions],
    )


class ChannelAdapter:
    def __init__(
        self,
        *,
        config_dir,
        data_dir,
        core_url: str,
        channel_config: str | ChannelAdapterConfig,
        gateway_transport: httpx.AsyncBaseTransport | None = None,
        core_transport: httpx.AsyncBaseTransport | None = None,
        run_loop: bool = True,
        env=None,
    ):
        self.core_channels = load_channels(config_dir)
        self.config = (
            channel_config
            if isinstance(channel_config, ChannelAdapterConfig)
            else load_channel_config(channel_config)
        )
        self.core_url = core_url.rstrip("/")
        self.run_loop = run_loop
        self.channels = {
            ch.id: ch for ch in self.core_channels.channels
            if ch.id in {b.channel_id for b in self.config.channels}
        }
        self.bindings: dict[str, ChannelBindingConfig] = {b.channel_id: b for b in self.config.channels}
        self.by_account: dict[str, ChannelBindingConfig] = {b.account_id: b for b in self.config.channels}
        self.store = ChannelStore(data_dir)
        token = resolve_gateway_token(self.config, env=env)
        self.gateway = ChannelGatewayClient(
            self.config.url,
            token=token,
            timeout_s=self.config.request_timeout_s,
            transport=gateway_transport,
        )
        self.core_http = httpx.AsyncClient(timeout=self.config.request_timeout_s, transport=core_transport, trust_env=False)
        self.pusher = EventPusher(self.store, self.core_http, self.core_url, batch_size=self.config.push_batch_size)
        self.accounts: dict[str, ChannelAccount] = {}
        self.caps: dict[str, ChannelCapabilities] = {}
        self.account_seen_at: dict[str, float] = {}
        self._tasks: list[asyncio.Task] = []
        self._stop = asyncio.Event()
        self._sse_fallback = False

    async def start(self) -> None:
        self._stop.clear()
        await self.refresh_metadata()
        if self.store.get_cursor(GLOBAL_CURSOR_SCOPE) is None and self.config.start_from == "latest":
            await self._anchor_latest_cursor()
        if self.run_loop and not self._tasks:
            self._tasks.append(asyncio.create_task(self._stream_loop()))
            self._tasks.append(asyncio.create_task(self._background_loop()))

    async def _anchor_latest_cursor(self) -> str | None:
        """Anchor initial cursor to the gateway tail without replaying historical events."""
        after: str | None = None
        latest: str | None = None
        for _ in range(50):
            try:
                page, gap = await self.gateway.list_events(after=after, limit=self.config.page_limit)
            except Exception as exc:
                log.warning("Hypo-Channel 锚定最新游标失败: %s", type(exc).__name__)
                return latest
            if gap is not None:
                latest = gap.latest_cursor or latest
                break
            if page is None:
                break
            if page.next_cursor:
                latest = page.next_cursor
            elif page.events:
                latest = page.events[-1].cursor
            if not page.has_more or not page.events or not latest or latest == after:
                break
            after = latest
        if latest:
            self.store.set_cursor(GLOBAL_CURSOR_SCOPE, latest)
            try:
                await self.gateway.ack(self.config.consumer, latest)
            except Exception as exc:
                log.debug("Hypo-Channel 锚定游标 ACK 失败: %s", type(exc).__name__)
        return latest

    async def aclose(self) -> None:
        self._stop.set()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
            self._tasks.clear()
        await self.gateway.aclose()
        await self.core_http.aclose()

    def reset_cursor(self) -> None:
        self.store.clear_cursors()

    def _touch_accounts_seen(self, *, account_id: str | None = None) -> None:
        """Advance liveness timestamps only for currently present live/catchup accounts."""
        now_mono = time.monotonic()
        if account_id is not None:
            account = self.accounts.get(account_id)
            if account is not None and account.status in ("live", "catchup"):
                self.account_seen_at[account_id] = now_mono
            return
        for known_id, account in self.accounts.items():
            if account.status in ("live", "catchup"):
                self.account_seen_at[known_id] = now_mono

    async def refresh_accounts(self) -> bool:
        """Lightweight account status refresh to keep healthy accounts fresh and catch silent drops."""
        try:
            resp = await self.gateway.list_accounts()
        except Exception as exc:
            log.warning("Hypo-Channel 刷新账号状态失败: %s", type(exc).__name__)
            return False
        now_mono = time.monotonic()
        seen_ids: set[str] = set()
        for account in resp.accounts:
            seen_ids.add(account.account_id)
            self.accounts[account.account_id] = account
            self.account_seen_at[account.account_id] = now_mono
        for missing_id in list(self.accounts):
            if missing_id not in seen_ids:
                self.accounts.pop(missing_id, None)
                self.account_seen_at.pop(missing_id, None)
                self.caps.pop(missing_id, None)
        return True

    async def refresh_metadata(self) -> None:
        if not await self.refresh_accounts():
            return
        for account_id in list(self.accounts):
            if account_id in self.by_account:
                try:
                    self.caps[account_id] = await self.gateway.get_capabilities(account_id)
                except Exception as exc:
                    log.warning("Hypo-Channel 刷新能力清单失败 account=%s: %s", account_id, type(exc).__name__)

    def _binding(self, channel_id: str) -> ChannelBindingConfig:
        binding = self.bindings.get(channel_id)
        if binding is None:
            raise AgentError("not_found", f"未知的 Hypo-Channel 渠道: {channel_id}")
        return binding

    def _require_writable(self, channel_id: str, *, action: str = "写操作") -> ChannelBindingConfig:
        binding = self._binding(channel_id)
        account = self.accounts.get(binding.account_id)
        caps = self.caps.get(binding.account_id)
        if binding.role == "observer" or (account is not None and account.role == "observer"):
            raise AgentError("forbidden", f"只读观测账号（observer）禁止执行{action}")
        if caps is not None and caps.read_only:
            raise AgentError("forbidden", f"上游账号声明 read_only，禁止执行{action}")
        if not binding.allow_send:
            raise AgentError("forbidden", f"渠道 {channel_id} 未开启 allow_send，禁止执行{action}")
        return binding

    def _is_channel_healthy(self, channel_id: str) -> bool:
        binding = self.bindings.get(channel_id)
        if binding is None:
            return False
        account = self.accounts.get(binding.account_id)
        if account is None:
            return False
        if account.status not in ("live", "catchup"):
            return False
        seen_at = self.account_seen_at.get(binding.account_id, 0.0)
        return (time.monotonic() - seen_at) <= self.config.health_stale_s

    def _is_suppressed_by_primary(self, binding: ChannelBindingConfig, event: ChannelEvent) -> bool:
        if binding.role != "observer" or not binding.suppress_places_when_channel_healthy:
            return False
        if event.address is None:
            return False
        conv_id = event.address.conversation_id
        for primary_id, convs in binding.suppress_places_when_channel_healthy.items():
            if conv_id in convs and self._is_channel_healthy(primary_id):
                return True
        return False

    def _place_allowed(self, binding: ChannelBindingConfig, event: ChannelEvent) -> bool:
        if event.address is None:
            return True
        conv_id = event.address.conversation_id
        if conv_id in binding.exclude_places:
            return False
        if binding.include_places and conv_id not in binding.include_places:
            return False
        return True

    def _send_target_allowed(self, binding: ChannelBindingConfig, conversation_id: str, place_id: str) -> bool:
        if binding.send_allow_all:
            return True
        return conversation_id in binding.send_allowlist or place_id in binding.send_allowlist

    def _record_sent(self, channel_id: str, request: AdapterSend, channel_message_id: str) -> OutboxMessage:
        message = OutboxMessage(**request.model_dump(), channel_message_id=channel_message_id, at=now())
        self.store.db.execute(
            "INSERT OR REPLACE INTO sent(channel, snd_id, request, message) VALUES(?,?,?,?)",
            (channel_id, request.snd_id, request.model_dump_json(), message.model_dump_json()),
        )
        return message

    async def _poll_task(self, account_id: str, task_id: str, binding: ChannelBindingConfig) -> WriteReceipt:
        deadline = time.monotonic() + binding.send_poll_timeout_s
        while True:
            receipt = await self.gateway.get_task(account_id, task_id)
            if receipt.status != "pending":
                return receipt
            if time.monotonic() >= deadline:
                return receipt
            await asyncio.sleep(binding.send_poll_interval_s)

    def _handle_receipt_error(self, channel_id: str, snd_id: str, receipt: WriteReceipt) -> None:
        self.store.put_write_receipt(channel_id, snd_id, receipt)
        if receipt.status == "needs_review":
            self.store.record_audit(
                channel_id,
                "needs_review",
                {
                    "snd_id": snd_id,
                    "idempotency_key": receipt.idempotency_key,
                    "task_id": receipt.task_id,
                    "error": receipt.error.model_dump() if receipt.error else None,
                },
            )
            raise AgentError(
                "duplicate",
                "needs_review: 上次发送结果不确定，已停止自动重发并记录审计日志",
                False,
            )
        if receipt.status == "failed":
            err = receipt.error
            raise ConfirmedSendFailed(
                err.code if err else "unavailable",
                err.message if err and err.message else "上游发送失败",
                bool(err.retryable) if err else False,
            )

    def _normalize_succeeded(self, channel_id: str, snd_id: str, receipt: WriteReceipt) -> tuple[WriteReceipt, str]:
        msg_id = receipt.message_id or f"msg-{snd_id}"
        if not receipt.message_id:
            receipt = receipt.model_copy(update={"message_id": msg_id})
            self.store.put_write_receipt(channel_id, snd_id, receipt)
        return receipt, msg_id

    async def _resolve_outbound_target(
        self, channel_id: str, binding: ChannelBindingConfig, body: AdapterSend
    ) -> tuple[str, str, str | None]:
        stored = self.store.get_conversation(channel_id, body.place_id)
        if stored is not None:
            return body.place_id, stored[0], body.topic or stored[1]
        for prefix, pkind in (("group:", "group"), ("channel:", "channel")):
            if body.place_id.startswith(prefix):
                stripped = body.place_id.removeprefix(prefix)
                stored_stripped = self.store.get_conversation(channel_id, stripped)
                if stored_stripped is not None:
                    return stripped, stored_stripped[0], body.topic or stored_stripped[1]
                return stripped, pkind, body.topic
        try:
            page = await self.gateway.list_conversations(binding.account_id, query=body.place_id, limit=20)
            for item in page.items:
                addr = item.address
                self.store.put_conversation(channel_id, addr.conversation_id, addr.kind, addr.thread_id)
                if addr.conversation_id == body.place_id:
                    return addr.conversation_id, addr.kind, body.topic or addr.thread_id
        except Exception:
            pass
        return infer_conversation_target(body.place_id, topic=body.topic)

    async def send(self, channel_id: str, body: AdapterSend) -> OutboxMessage:
        binding = self._require_writable(channel_id, action="发送消息")
        caps = self.caps.get(binding.account_id)
        resolved_target = await self._resolve_outbound_target(channel_id, binding, body)
        req = adapter_send_to_channel_request(
            body,
            core_files_dir=self.config.core_files_dir,
            wait_ms=binding.send_wait_ms,
            capabilities=caps,
            resolved_target=resolved_target,
        )
        if not self._send_target_allowed(binding, req.conversation_id, body.place_id):
            raise AgentError("forbidden", f"目标会话 {req.conversation_id} 不在发送白名单内")

        entry = self.store.get_write_receipt_entry(channel_id, body.snd_id)
        cached, attempt = entry if entry is not None else (None, 0)
        next_attempt = 1
        if cached is not None:
            if cached.status == "succeeded":
                _, msg_id = self._normalize_succeeded(channel_id, body.snd_id, cached)
                return self._record_sent(channel_id, body, msg_id)
            if cached.status == "needs_review":
                raise AgentError(
                    "duplicate",
                    "needs_review: 上次发送结果不确定，已停止自动重发并记录审计日志",
                    False,
                )
            if cached.status == "pending" and cached.task_id:
                polled = await self._poll_task(binding.account_id, cached.task_id, binding)
                self.store.put_write_receipt(channel_id, body.snd_id, polled, attempt=attempt)
                if polled.status == "succeeded":
                    _, msg_id = self._normalize_succeeded(channel_id, body.snd_id, polled)
                    return self._record_sent(channel_id, body, msg_id)
                self._handle_receipt_error(channel_id, body.snd_id, polled)
                raise AgentError("timeout", "pending: 发送任务仍在等待终态，请稍后查询", True)
            if cached.status == "failed":
                if cached.error and cached.error.retryable:
                    next_attempt = attempt + 1
                else:
                    self._handle_receipt_error(channel_id, body.snd_id, cached)

        idem_key = (
            f"hypo:{channel_id}:{body.snd_id}"
            if next_attempt == 1
            else f"hypo:{channel_id}:{body.snd_id}:a{next_attempt}"
        )
        try:
            _, receipt = await self.gateway.send_message(binding.account_id, req, idem_key)
        except ChannelGatewayError as exc:
            raise AgentError(exc.code, str(exc), exc.retryable) from None
        if receipt.status == "succeeded" and not receipt.message_id:
            receipt = receipt.model_copy(update={"message_id": f"msg-{body.snd_id}"})
        self.store.put_write_receipt(channel_id, body.snd_id, receipt, attempt=next_attempt)
        if receipt.status == "pending" and receipt.task_id:
            receipt = await self._poll_task(binding.account_id, receipt.task_id, binding)
            if receipt.status == "succeeded" and not receipt.message_id:
                receipt = receipt.model_copy(update={"message_id": f"msg-{body.snd_id}"})
            self.store.put_write_receipt(channel_id, body.snd_id, receipt, attempt=next_attempt)
        if receipt.status == "succeeded":
            _, msg_id = self._normalize_succeeded(channel_id, body.snd_id, receipt)
            return self._record_sent(channel_id, body, msg_id)
        self._handle_receipt_error(channel_id, body.snd_id, receipt)
        raise AgentError("timeout", "pending: 发送任务仍在等待终态，请稍后查询", True)

    async def send_status(self, channel_id: str, snd_id: str) -> SendStatus:
        binding = self._binding(channel_id)
        cached = self.store.get_write_receipt(channel_id, snd_id)
        if cached is not None:
            if cached.status in ("pending", "needs_review") and cached.task_id:
                try:
                    polled = await self.gateway.get_task(binding.account_id, cached.task_id)
                    if polled.status == "succeeded" and not polled.message_id:
                        polled = polled.model_copy(update={"message_id": f"msg-{snd_id}"})
                    self.store.put_write_receipt(channel_id, snd_id, polled)
                    cached = polled
                except ChannelGatewayError:
                    pass
            if cached.status == "succeeded":
                _, msg_id = self._normalize_succeeded(channel_id, snd_id, cached)
                return SendStatus(state="sent", channel_message_id=msg_id)
            if cached.status == "pending":
                raise AgentError("timeout", "pending: 发送任务仍在等待终态，请稍后查询", True)
            if cached.status == "needs_review":
                raise AgentError("unavailable", "needs_review: 上次发送结果待核查，已停止自动重发", True)
            if cached.status == "failed":
                if cached.error and cached.error.retryable:
                    return SendStatus(state="not_seen")
                err = cached.error
                raise ConfirmedSendFailed(
                    err.code if err else "unavailable",
                    err.message if err and err.message else "上游发送失败",
                    False,
                )
        return self.store.status(channel_id, snd_id)

    def capabilities(self, channel_id: str) -> AdapterCapabilities:
        binding = self._binding(channel_id)
        return _to_adapter_capabilities(
            binding,
            self.caps.get(binding.account_id),
            self.accounts.get(binding.account_id),
        )

    def raw_capabilities(self, channel_id: str) -> ChannelCapabilities:
        binding = self._binding(channel_id)
        caps = self.caps.get(binding.account_id)
        if caps is not None:
            return caps
        return ChannelCapabilities(read_only=(binding.role == "observer" or not binding.allow_send))

    def health(self, channel_id: str) -> Health:
        self._binding(channel_id)
        return protocol.health(self.store, channel_id)

    async def health_detail(self, channel_id: str) -> dict[str, Any]:
        binding = self._binding(channel_id)
        account = self.accounts.get(binding.account_id)
        return {
            "ok": self._is_channel_healthy(channel_id),
            "channel_id": channel_id,
            "account_id": binding.account_id,
            "platform": binding.platform,
            "role": account.role if account else binding.role,
            "native_self_id": account.native_self_id if account else binding.native_self_id,
            "status": account.status if account else "unknown",
            "cursor": self.store.get_cursor(GLOBAL_CURSOR_SCOPE),
            "sse_mode": "poll_fallback" if (not self.config.use_sse or self._sse_fallback) else "sse",
        }

    async def typing(self, channel_id: str, conversation_id: str, req: TypingRequest) -> WriteReceipt:
        binding = self._require_writable(channel_id, action="更新输入状态")
        caps = self.caps.get(binding.account_id)
        if caps is not None and not caps.presence.typing_indicator:
            raise AgentError("invalid_request", "当前渠道未声明 supports typing_indicator 能力")
        idem_key = f"hypo:typing:{channel_id}:{conversation_id}:{uuid.uuid4().hex}"
        try:
            return await self.gateway.send_typing(binding.account_id, conversation_id, req, idem_key)
        except ChannelGatewayError as exc:
            raise AgentError(exc.code, str(exc), exc.retryable) from None

    async def list_contact_requests(self, channel_id: str) -> dict[str, Any]:
        binding = self._binding(channel_id)
        try:
            page = await self.gateway.list_contact_requests(binding.account_id)
        except ChannelGatewayError as exc:
            raise AgentError(exc.code, str(exc), exc.retryable) from None
        return page.model_dump(mode="json")

    async def _await_action_receipt(self, binding: ChannelBindingConfig, receipt: WriteReceipt, *, label: str) -> WriteReceipt:
        if receipt.status == "pending" and receipt.task_id:
            receipt = await self._poll_task(binding.account_id, receipt.task_id, binding)
        if receipt.status == "failed":
            err = receipt.error
            raise AgentError(
                err.code if err else "unavailable",
                err.message if err and err.message else f"{label}失败",
                err.retryable if err else False,
            )
        if receipt.status == "needs_review":
            raise AgentError("unavailable", f"needs_review: {label}结果待核查，已停止自动重试", True)
        if receipt.status == "pending":
            raise AgentError("timeout", f"pending: {label}仍在等待终态，请稍后查询", True)
        return receipt

    async def decide_contact_request(self, channel_id: str, request_id: str, req: ContactRequestDecision) -> WriteReceipt:
        binding = self._require_writable(channel_id, action="审批联系人/入群申请")
        caps = self.caps.get(binding.account_id)
        if caps is not None and not caps.contacts.manage_requests:
            raise AgentError("invalid_request", "当前渠道未声明 contacts.manage_requests 能力")
        idem_key = f"hypo:cr:{channel_id}:{request_id}:{req.decision}:{req.expected_version or 'latest'}"
        try:
            receipt = await self.gateway.decide_contact_request(binding.account_id, request_id, req, idem_key)
        except ChannelGatewayError as exc:
            raise AgentError(exc.code, str(exc), exc.retryable) from None
        return await self._await_action_receipt(binding, receipt, label="审批联系人/入群申请")

    async def call_extension(self, channel_id: str, action: str, req: ExtensionActionRequest) -> WriteReceipt:
        binding = self._binding(channel_id)
        caps = self.caps.get(binding.account_id)
        spec = next((item for item in (caps.extensions if caps else ()) if item.name == action), None)
        if caps is not None and spec is None:
            raise AgentError("not_found", f"当前渠道未声明扩展动作 {action}")
        if spec is None or spec.effect == "write":
            self._require_writable(channel_id, action=f"扩展写动作 {action}")
        elif binding.role == "observer":
            # Observer read extensions are permitted only when explicitly declared effect='read'.
            account = self.accounts.get(binding.account_id)
            if account is not None and account.role == "observer" and spec.effect != "read":
                raise AgentError("forbidden", f"只读观测账号禁止执行写动作 {action}")
        digest = hashlib.sha256(json.dumps(req.args, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]
        idem_key = f"hypo:ext:{channel_id}:{action}:{digest}"
        try:
            receipt = await self.gateway.call_extension(binding.account_id, action, req, idem_key)
        except ChannelGatewayError as exc:
            raise AgentError(exc.code, str(exc), exc.retryable) from None
        return await self._await_action_receipt(binding, receipt, label=f"扩展动作 {action}")

    async def list_conversations(self, channel_id: str, *, query: str = "", cursor: str | None = None, limit: int = 50) -> dict[str, Any]:
        binding = self._binding(channel_id)
        try:
            page = await self.gateway.list_conversations(binding.account_id, query=query, cursor=cursor, limit=limit)
        except ChannelGatewayError as exc:
            raise AgentError(exc.code, str(exc), exc.retryable) from None
        for item in page.items:
            addr = item.address
            self.store.put_conversation(channel_id, addr.conversation_id, addr.kind, addr.thread_id)
        return page.model_dump(mode="json")

    async def resolve_target(self, channel_id: str, req: ResolveTargetRequest) -> dict[str, Any]:
        binding = self._binding(channel_id)
        try:
            resp = await self.gateway.resolve_target(binding.account_id, req)
        except ChannelGatewayError as exc:
            raise AgentError(exc.code, str(exc), exc.retryable) from None
        if resp.address is not None:
            self.store.put_conversation(channel_id, resp.address.conversation_id, resp.address.kind, resp.address.thread_id)
        for cand in resp.candidates:
            addr = cand.address
            self.store.put_conversation(channel_id, addr.conversation_id, addr.kind, addr.thread_id)
        return resp.model_dump(mode="json")

    async def get_forward(self, channel_id: str, forward_id: str) -> dict[str, Any]:
        binding = self._binding(channel_id)
        try:
            return await self.gateway.get_forward(binding.account_id, forward_id)
        except ChannelGatewayError as exc:
            raise AgentError(exc.code, str(exc), exc.retryable) from None

    async def fetch_attachments(
        self,
        channel_id: str,
        *,
        asset_ids: list[str],
        variant: str = "original",
    ) -> AttachmentBatch:
        binding = self._binding(channel_id)
        items: list[AttachmentResult] = []
        for asset_id in asset_ids:
            try:
                meta = await self.gateway.get_asset_meta(binding.account_id, asset_id)
                if meta.status != "available":
                    items.append(AttachmentResult(name=meta.name or asset_id, status=meta.status))
                    continue
                part = await self.gateway.download_asset(
                    binding.account_id,
                    asset_id,
                    variant=variant,
                    core_files_dir=self.config.core_files_dir,
                    channel_id=channel_id,
                    max_bytes=self.config.attachment_max_bytes,
                    name_hint=meta.name,
                    kind_hint=meta.kind,
                )
                items.append(AttachmentResult(name=part.name or asset_id, status="available", content=part))
            except ChannelGatewayError as exc:
                status = "not_found" if exc.status_code == 404 else ("forbidden" if exc.status_code == 403 else "failed")
                items.append(AttachmentResult(name=asset_id, status=status))
            except Exception:
                items.append(AttachmentResult(name=asset_id, status="failed"))
        return AttachmentBatch(items=items)

    async def _fetch_available_assets(self, binding: ChannelBindingConfig, event: ChannelEvent) -> tuple[dict[str, RawContent], list[str], set[str]]:
        if event.type not in ("message.created", "message.edited"):
            return {}, [], set()
        try:
            blocks = extract_event_blocks(event)
        except Exception:
            return {}, [], set()
        asset_ids = collect_asset_ids(blocks, only_pending=False)
        pending_ids = set(collect_asset_ids(blocks, only_pending=True))
        fetched: dict[str, RawContent] = {}
        preview_only: set[str] = set()
        for asset_id in asset_ids:
            if asset_id in pending_ids:
                continue
            try:
                meta = await self.gateway.get_asset_meta(binding.account_id, asset_id)
                if meta.status == "pending":
                    pending_ids.add(asset_id)
                    continue
                if meta.status != "available":
                    continue
                can_fetch_original = (
                    meta.kind not in ("image", "sticker")
                    or (meta.original_available and (meta.size is None or meta.size <= self.config.attachment_max_bytes))
                )
                variant = "original" if can_fetch_original else "preview"
                fetched[asset_id] = await self.gateway.download_asset(
                    binding.account_id,
                    asset_id,
                    variant=variant,
                    core_files_dir=self.config.core_files_dir,
                    channel_id=binding.channel_id,
                    max_bytes=self.config.attachment_max_bytes,
                    name_hint=meta.name,
                    kind_hint=meta.kind,
                )
                if variant == "preview":
                    preview_only.add(asset_id)
            except Exception as exc:
                log.debug("Hypo-Channel 附件拉取延后 asset=%s: %s", asset_id, type(exc).__name__)
        return fetched, sorted(pending_ids), preview_only

    async def _notify_contact_request(self, binding: ChannelBindingConfig, event: ChannelEvent) -> None:
        if binding.role == "observer" or event.contact_request is None:
            return
        channel = self.channels.get(binding.channel_id)
        if channel is None:
            return
        req = event.contact_request

        def clamp(val: str | None, limit: int) -> str | None:
            return val[:limit] if val is not None else None

        payload = {
            "account": binding.account_id[:128],
            "request_id": req.request_id[:200],
            "version": (req.version or event.event_id)[:200],
            "peer_id": clamp(req.requester_id, 128),
            "display_name": clamp(req.requester_name, 128),
            "message": clamp(req.message, 500),
            "state": clamp(req.state, 64),
            "request_kind": req.request_kind[:32],
            "target_conversation_id": clamp(req.target_conversation_id, 200),
        }
        try:
            response = await self.core_http.post(
                f"{self.core_url}/v1/channels/{binding.channel_id}/contact-requests",
                headers={"Authorization": f"Bearer {channel.token}"},
                json=payload,
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            log.warning("Hypo-Channel 转发 contact.request 提醒到 Core 失败 channel=%s: %s", binding.channel_id, exc)

    async def handle_event(self, event: ChannelEvent, *, ack: bool = True) -> bool:
        """Process one ``ChannelEvent``: persist RawEvent + cursor FIRST, then ACK upstream."""
        if event.type == "account.status":
            status = event.payload.get("status")
            existing = self.accounts.get(event.account_id)
            if existing is not None and isinstance(status, str):
                self.accounts[event.account_id] = existing.model_copy(update={"status": status})
                self.account_seen_at[event.account_id] = time.monotonic()
            self.store.set_cursor(GLOBAL_CURSOR_SCOPE, event.cursor)
            if ack:
                await self.gateway.ack(self.config.consumer, event.cursor)
            return True

        self._touch_accounts_seen(account_id=event.account_id)
        binding = self.by_account.get(event.account_id)
        if binding is None:
            self.store.set_cursor(GLOBAL_CURSOR_SCOPE, event.cursor)
            if ack:
                await self.gateway.ack(self.config.consumer, event.cursor)
            return False

        if event.address is not None:
            self.store.put_conversation(
                binding.channel_id,
                event.address.conversation_id,
                event.address.kind,
                event.address.thread_id,
            )

        if not self._place_allowed(binding, event) or self._is_suppressed_by_primary(binding, event):
            self.store.set_cursor(GLOBAL_CURSOR_SCOPE, event.cursor)
            if ack:
                await self.gateway.ack(self.config.consumer, event.cursor)
            return False

        account = self.accounts.get(binding.account_id)
        fetched, pending_assets, preview_only = await self._fetch_available_assets(binding, event)
        raw, extra_pending = channel_event_to_raw_event(
            event,
            binding,
            fetched_assets=fetched,
            preview_only_assets=preview_only,
            native_self_id=account.native_self_id if account else binding.native_self_id,
            account_role=account.role if account else binding.role,
        )
        if raw is not None:
            try:
                self.store.enqueue(binding.channel_id, raw)
            except AgentError as exc:
                if exc.error.code != "duplicate":
                    raise
            message_id = str(event.payload.get("message_id") or event.event_id)
            delays = self.config.attachment_pending_retry_delays_s
            first_delay = delays[0] if delays else 1.0
            for asset_id in dict.fromkeys([*pending_assets, *extra_pending]):
                self.store.queue_pending_attachment(
                    binding.channel_id,
                    message_id,
                    asset_id,
                    raw.place.model_dump_json(),
                    raw.sender.model_dump_json(),
                    raw.occurred_at.isoformat(),
                    time.time() + first_delay,
                )
        # Cursor MUST be persisted before acknowledging upstream!
        self.store.set_cursor(GLOBAL_CURSOR_SCOPE, event.cursor)
        if ack:
            await self.gateway.ack(self.config.consumer, event.cursor)
        if event.type == "contact.request":
            await self._notify_contact_request(binding, event)
        return raw is not None

    async def handle_gap(self, gap: GapError) -> str | None:
        """Record audit entry for ``410 gap`` and safely resync to the latest available cursor."""
        old_cursor = self.store.get_cursor(GLOBAL_CURSOR_SCOPE)
        self.store.record_audit(
            "__gateway__",
            "gap",
            {
                "old_cursor": old_cursor,
                "oldest_cursor": gap.oldest_cursor,
                "latest_cursor": gap.latest_cursor,
                "message": gap.message,
            },
        )
        log.warning("Hypo-Channel 游标越界（410 gap），执行安全重同步 old=%s oldest=%s latest=%s",
                    old_cursor, gap.oldest_cursor, gap.latest_cursor)
        page, _ = await self.gateway.list_events(after=None, limit=self.config.page_limit)
        if page is None:
            return None
        for event in page.events:
            await self.handle_event(event, ack=True)
        latest = page.next_cursor or (page.events[-1].cursor if page.events else gap.latest_cursor)
        if latest:
            self.store.set_cursor(GLOBAL_CURSOR_SCOPE, latest)
            await self.gateway.ack(self.config.consumer, latest)
        return latest

    async def catchup_once(self) -> int:
        """Incrementally pull events via ``GET /v1/events?after=<cursor>``."""
        count = 0
        while True:
            after = self.store.get_cursor(GLOBAL_CURSOR_SCOPE)
            page, gap = await self.gateway.list_events(after=after, limit=self.config.page_limit)
            if gap is not None:
                await self.handle_gap(gap)
                return count
            if page is None or not page.events:
                if page is not None:
                    self._touch_accounts_seen()
                return count
            self._touch_accounts_seen()
            for event in page.events:
                await self.handle_event(event, ack=True)
                count += 1
            if not page.has_more:
                return count

    async def retry_pending_attachments(self, *, now_ts: float | None = None) -> int:
        current = time.time() if now_ts is None else now_ts
        emitted = 0
        delays = self.config.attachment_pending_retry_delays_s
        for channel_id, binding in self.bindings.items():
            rows = self.store.due_pending_attachments(channel_id, current, self.config.attachment_pending_batch_limit)
            for row in rows:
                message_id, asset_id, attempts = row["message_id"], row["asset_id"], row["attempts"]
                try:
                    meta = await self.gateway.get_asset_meta(binding.account_id, asset_id)
                except Exception:
                    meta = None
                if meta is not None and meta.status == "available":
                    try:
                        can_fetch_original = (
                            meta.kind not in ("image", "sticker")
                            or (meta.original_available and (meta.size is None or meta.size <= self.config.attachment_max_bytes))
                        )
                        variant = "original" if can_fetch_original else "preview"
                        part = await self.gateway.download_asset(
                            binding.account_id,
                            asset_id,
                            variant=variant,
                            core_files_dir=self.config.core_files_dir,
                            channel_id=channel_id,
                            max_bytes=self.config.attachment_max_bytes,
                            name_hint=meta.name,
                            kind_hint=meta.kind,
                        )
                        dims = {}
                        if meta.original_width and meta.original_height:
                            dims = {
                                "original_width": meta.original_width,
                                "original_height": meta.original_height,
                                "preview_only": variant == "preview",
                            }
                        meta_v1 = {
                            "attachment_update": True,
                            "asset_id": asset_id,
                            "asset_ids": [asset_id],
                        }
                        if part.path:
                            meta_v1["asset_paths"] = {part.path: asset_id}
                        if dims:
                            meta_v1["asset_dimensions"] = {asset_id: dims}
                        elif variant == "preview":
                            meta_v1["asset_dimensions"] = {asset_id: {"preview_only": True}}
                        update_event = RawEvent(
                            dedup_key=f"{channel_id}:attachment-update:{message_id}:{asset_id}",
                            occurred_at=now(),
                            seen_from="owner" if binding.role == "observer" else "assistant",
                            from_self=False,
                            place=Place.model_validate_json(row["place_json"]),
                            sender=Sender.model_validate_json(row["sender_json"]),
                            content=[part],
                            reply_to=message_id,
                            metadata={"channel_v1": meta_v1},
                        )
                        self.store.enqueue(channel_id, update_event)
                        self.store.remove_pending_attachment(channel_id, message_id, asset_id)
                        emitted += 1
                        continue
                    except Exception:
                        pass
                elif meta is not None and meta.status in ("failed", "unsupported"):
                    self.store.remove_pending_attachment(channel_id, message_id, asset_id)
                    continue
                if attempts >= len(delays):
                    self.store.remove_pending_attachment(channel_id, message_id, asset_id)
                    continue
                self.store.bump_pending_attachment(channel_id, message_id, asset_id, attempts + 1, current + delays[attempts])
        return emitted

    async def flush_all(self) -> None:
        for channel_id, channel in self.channels.items():
            try:
                await self.pusher.flush(channel_id, channel.token)
            except AgentError as exc:
                log.debug("Hypo-Channel 推送 Core 退避 channel=%s: %s", channel_id, exc.error.code)

    async def _stream_loop(self) -> None:
        backoff = self.config.sse_reconnect_min_s
        while not self._stop.is_set():
            try:
                if not self.config.use_sse or self._sse_fallback:
                    await self.catchup_once()
                    await self.flush_all()
                    await asyncio.sleep(self.config.poll_interval_s)
                    continue
                after = self.store.get_cursor(GLOBAL_CURSOR_SCOPE)
                async for event, gap in self.gateway.stream_events(after=after, on_heartbeat=self._touch_accounts_seen):
                    if self._stop.is_set():
                        return
                    backoff = self.config.sse_reconnect_min_s
                    if gap is not None:
                        await self.handle_gap(gap)
                        break
                    if event is not None:
                        await self.handle_event(event, ack=True)
                        await self.flush_all()
            except asyncio.CancelledError:
                raise
            except ChannelGatewayError as exc:
                if exc.status_code in (404, 405, 501):
                    log.info("Hypo-Channel SSE 端点不可用（%s），自动回退游标轮询", exc.status_code)
                    self._sse_fallback = True
                    continue
                log.warning("Hypo-Channel SSE 断开，%.2fs 后重连补收: %s", backoff, exc)
                await asyncio.sleep(backoff)
                backoff = min(self.config.sse_reconnect_max_s, backoff * 2)
                try:
                    await self.catchup_once()
                except Exception:
                    pass
            except Exception as exc:
                log.warning("Hypo-Channel 事件流异常，%.2fs 后重连: %s", backoff, type(exc).__name__)
                await asyncio.sleep(backoff)
                backoff = min(self.config.sse_reconnect_max_s, backoff * 2)

    async def _background_loop(self) -> None:
        refresh_interval = min(15.0, max(0.05, self.config.health_stale_s / 3.0))
        last_refresh = time.monotonic()
        while not self._stop.is_set():
            try:
                await asyncio.sleep(self.config.poll_interval_s)
                if (time.monotonic() - last_refresh) >= refresh_interval:
                    await self.refresh_accounts()
                    last_refresh = time.monotonic()
                await self.retry_pending_attachments()
                await self.flush_all()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("Hypo-Channel 后台循环异常: %s", type(exc).__name__)
