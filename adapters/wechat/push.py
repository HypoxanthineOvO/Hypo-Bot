"""微信送核心的失败日志；不改变 kit 的留存与重送行为。"""
import hmac
import time
from datetime import datetime, timezone

import httpx
from pydantic import ValidationError

from adapters.kit import EventPusher
from hypo_agent.schema import AgentError
from .source import log


def diagnostic_id(token: str, dedup_key: str) -> str:
    # 微信消息 id 可能是低熵的数字，不能用裸哈希。仅有日志的人无法反查原始 id。
    message = b"hypo-agent/wechat-push/v1\0" + dedup_key.encode("utf-8")
    return hmac.digest(token.encode("utf-8"), message, "sha256").hex()[:24]


def failure_reason(error: AgentError) -> tuple[str, int | None]:
    cause = error.__cause__
    if isinstance(cause, httpx.HTTPStatusError):
        return "http_status", cause.response.status_code
    if isinstance(cause, httpx.RequestError):
        return type(cause).__name__, None
    if isinstance(cause, ValidationError):
        return "invalid_schema", None
    if isinstance(cause, ValueError):
        return "invalid_json", None
    if error.error.code == "invalid_request" and cause is None:
        return "unknown_ack", None
    return "other", None


class WechatEventPusher(EventPusher):
    async def _post(self, channel_id, token, pending):
        started = time.monotonic()
        try:
            return await super()._post(channel_id, token, pending)
        except AgentError as exc:
            reason, status = failure_reason(exc)
            at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            elapsed_ms = round((time.monotonic() - started) * 1000)
            ids = ",".join(diagnostic_id(token, event.dedup_key) for event in pending)
            log.warning("%s 送核心失败（%s），下一轮重送：%s cause=%s http_status=%s elapsed_ms=%d "
                        "batch_size=%d event_refs=%s", at, channel_id, exc.error.code, reason,
                        status if status is not None else "-", elapsed_ms, len(pending), ids)
            raise
