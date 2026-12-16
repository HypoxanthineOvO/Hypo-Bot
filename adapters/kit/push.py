"""至少投递一次：只有核心明确确认过的事件才推进读取位置。

每次最多送 batch_size 条（默认 100）；一批全部确认或隔离且装满时接着送下一批，
否则停下，剩下的留到下次 flush。
"""
import asyncio
import hmac
import logging
from datetime import timedelta
from random import uniform
from time import monotonic
import httpx
from pydantic import ValidationError
from hypo_agent.schema import AgentError, EventsRequest, EventsResponse, now

DEFAULT_BATCH_SIZE = 100
RETRY_DELAYS_S = (2, 5, 15, 30, 60)
REJECTION_RETRY_DELAY = timedelta(hours=1)
log = logging.getLogger(__name__)


class RejectedBatch(Exception):
    def __init__(self, response):
        self.status = response.status_code
        self.model_mismatch = False
        if self.status == 400:
            try:
                body = response.json()
            except ValueError:
                return
            if isinstance(body, dict):
                # Core flattens FastAPI validation locations into the error message.
                detail = body.get("detail")
                self.model_mismatch = (
                    body.get("code") == "invalid_request"
                    and str(body.get("message")).startswith("参数不正确：body.events")
                    or isinstance(detail, list) and any(
                        isinstance(item, dict) and isinstance(item.get("loc"), list)
                        and item["loc"][:2] == ["body", "events"] for item in detail)
                )


def event_rejection(response):
    if response.status_code in (400, 409, 413):
        return True
    if response.status_code not in (403, 404, 422):
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    if not isinstance(body, dict):
        return False
    if response.status_code == 422:
        return body.get("code") == "invalid_request" or bool(body.get("detail") and isinstance(body["detail"], list))
    return (body.get("code") in ("forbidden", "not_found")
            and body.get("message") not in ("接口不存在", "渠道不存在或未启用"))


class EventPusher:
    def __init__(self, store, http, core_url, batch_size=DEFAULT_BATCH_SIZE):
        if batch_size < 1:
            raise ValueError("batch_size 至少为 1")
        self.store, self.http = store, http
        self.core_url = core_url.rstrip("/")
        self.batch_size = batch_size
        self.locks = {}
        self.consecutive_failures = {}
        self.next_allowed_at = {}
        self.report_cooldown = False

    async def flush(self, channel_id, token, *, max_batches=None):
        lock = self.locks.setdefault(channel_id, asyncio.Lock())
        async with lock:
            accepted = []
            remaining = self.next_allowed_at.get(channel_id, 0) - monotonic()
            if remaining > 0:
                if self.report_cooldown:
                    error = AgentError("unavailable", "核心推送处于退避期", True)
                    error.error.retry_after_s = remaining
                    raise error
                return EventsResponse(accepted=accepted)
            requeued = self.store.requeue_version_rejections(
                channel_id, now() - REJECTION_RETRY_DELAY, self.batch_size)
            if requeued:
                log.info("inbound_events_requeued reason=version_rejection_ttl channel=%s count=%d",
                         channel_id, requeued)
            batches = 0
            while max_batches is None or batches < max_batches:
                pending = self.store.pending(channel_id, self.batch_size)
                if not pending:
                    break
                batches += 1
                try:
                    confirmed, resolved = await self._isolate(channel_id, token, pending)
                except AgentError:
                    failures = self.consecutive_failures.get(channel_id, 0) + 1
                    delay = RETRY_DELAYS_S[min(failures, len(RETRY_DELAYS_S)) - 1]
                    self.consecutive_failures[channel_id] = failures
                    self.next_allowed_at[channel_id] = monotonic() + delay * uniform(.9, min(1.1, 60 / delay))
                    raise
                self.consecutive_failures.pop(channel_id, None)
                self.next_allowed_at.pop(channel_id, None)
                accepted.extend(confirmed)
                if len(pending) < self.batch_size or not resolved:
                    break
            return EventsResponse(accepted=accepted)

    async def _isolate(self, channel_id, token, pending):
        try:
            result = await self._post(channel_id, token, pending)
        except RejectedBatch as exc:
            if len(pending) == 1:
                key = pending[0].dedup_key
                self.store.reject_event(channel_id, key, exc.status, model_mismatch=exc.model_mismatch)
                ref = hmac.digest(token.encode(), key.encode(), "sha256").hex()[:24]
                log.error("inbound_event_rejected channel=%s event_ref=%s http_status=%s", channel_id, ref, exc.status)
                return [], True
            middle = len(pending) // 2
            left, left_resolved = await self._isolate(channel_id, token, pending[:middle])
            right, right_resolved = await self._isolate(channel_id, token, pending[middle:])
            return left + right, left_resolved and right_resolved
        unconfirmed = len(pending) - len(set(result.accepted))
        if unconfirmed:
            log.warning("inbound_events_pending reason=partial_ack channel=%s count=%d", channel_id, unconfirmed)
        return result.accepted, not unconfirmed

    async def _post(self, channel_id, token, pending):
        try:
            response = await self.http.post(
                self.core_url + f"/v1/channels/{channel_id}/events",
                headers={"Authorization": f"Bearer {token}"},
                json=EventsRequest(events=pending).model_dump(mode="json"))
            if event_rejection(response):
                raise RejectedBatch(response)
            response.raise_for_status()
            result = EventsResponse.model_validate(response.json())
        except (httpx.HTTPError, ValueError, ValidationError) as exc:
            raise AgentError("unavailable", "核心未确认，消息留存等待重送", True) from exc
        posted = {event.dedup_key for event in pending}
        if not set(result.accepted) <= posted:
            raise AgentError("invalid_request", "核心确认了未提交的事件")
        self.store.acknowledge(channel_id, result.accepted)
        return result
