"""Normalize adapter HTTP responses into definite failures or unknown outcomes (Layer 0)."""
from __future__ import annotations

import asyncio
import re

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from hypo_agent.egress import EgressSealError, enforce_egress_seal
from hypo_agent.schema import AgentError, Error
from hypo_agent.shared.partial_send import PARTIAL_SEND_HEADER, PartialSend

DEFINITE_SEND_ERRORS = {"forbidden", "invalid_request", "unauthorized"}


class AdapterReply(BaseModel):
    model_config = ConfigDict(extra="allow")


class AdapterFailure(Exception):
    def __init__(self, error, ambiguous=False, *, response=None, terminal=False):
        self.error, self.ambiguous, self.response = error, ambiguous, response
        self.terminal = terminal
        super().__init__(error.message)


def send_timeout_for(file_count):
    return min(75.0, 35.0 + 10.0 * file_count) if file_count else 20.0


async def call(ctx, channel, method, path, model, body=None, *, timeout_cap=None):
    try:
        enforce_egress_seal(channel.endpoint)
    except EgressSealError as exc:
        raise AdapterFailure(Error(code="forbidden", message=str(exc))) from exc
    is_send = method == "POST" and path == "/v1/send"
    is_query = method == "GET" and path.startswith("/v1/send/")
    options = {}
    budget = None
    connect = 3.0
    if is_send:
        files = sum(part["type"] in ("file", "sticker") for part in (body or {}).get("content", ()))
        budget = send_timeout_for(files)
        connect = 5.0 if files else 3.0
    elif method == "POST" and (
        path in ("/v1/wechat/social", "/v1/wechat/forwards", "/v1/wechat/recall", "/v1/wechat/stickers/cloud")
        or path.endswith("/media-transfers")
    ):
        budget = send_timeout_for(1)
    elif is_query:
        budget = 10.0
    elif method == "GET" and re.fullmatch(
        r"/v1/wechat/(?:messages|moments)/[^/]+/article",
        path.partition("?")[0],
    ):
        budget = 55.0
    try:
        if timeout_cap is not None and timeout_cap <= 0:
            raise TimeoutError
        http = ctx.http_for(channel.endpoint)
        if budget is not None:
            if timeout_cap is not None:
                budget = min(budget, timeout_cap)
            options["timeout"] = httpx.Timeout(budget, connect=min(connect, budget))
        elif timeout_cap is not None:
            budget = timeout_cap
            options["timeout"] = httpx.Timeout(**{
                phase: budget if value is None else min(value, budget)
                for phase, value in http.timeout.as_dict().items()
            })
        async with asyncio.timeout(budget):
            response = await http.request(
                method,
                channel.endpoint.rstrip("/") + path,
                headers={"Authorization": f"Bearer {channel.token}"},
                json=body,
                **options,
            )
    except TimeoutError as exc:
        raise AdapterFailure(
            Error(code="timeout", message="适配器暂未返回结果", retryable=True),
            ambiguous=is_send,
        ) from exc
    except httpx.TransportError as exc:
        code = "timeout" if isinstance(exc, httpx.TimeoutException) else "unavailable"
        raise AdapterFailure(
            Error(code=code, message="适配器暂未返回结果", retryable=True),
            ambiguous=is_send and not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)),
        ) from exc
    try:
        data = response.json()
    except ValueError as exc:
        raise AdapterFailure(
            Error(code="unavailable", message="适配器返回无法识别", retryable=True),
            ambiguous=is_send,
        ) from exc
    confirmed = response.headers.get("X-Hypo-Send-Outcome") == "not_sent"
    if not response.is_success:
        try:
            error = Error.model_validate(data)
        except ValidationError:
            error = Error(code="unavailable", message="适配器未返回明确错误", retryable=True)
            raise AdapterFailure(error, ambiguous=is_send)
        receipt = error.model_dump(mode="json", exclude_none=True)
        partial = response.headers.get(PARTIAL_SEND_HEADER)
        if partial and response.status_code == 409 and error.code == "duplicate" and not error.retryable:
            try:
                receipt["partial_failure"] = PartialSend.model_validate_json(partial).model_dump(exclude_none=True)
            except ValidationError:
                pass
        raise AdapterFailure(
            error,
            ambiguous=is_send and not confirmed and error.code not in DEFINITE_SEND_ERRORS,
            response=receipt,
            terminal=is_query and not error.retryable and (error.code == "duplicate" or confirmed),
        )
    try:
        result = model.model_validate(data)
    except ValidationError as exc:
        raise AdapterFailure(
            Error(code="unavailable", message="适配器结果字段不完整", retryable=True),
            ambiguous=is_send,
        ) from exc
    if is_query and confirmed and result.state == "not_seen":
        raise AdapterFailure(Error(code="unavailable", message="渠道确认未发送"), response=data, terminal=True)
    return result


async def adapter_call(ctx, channel, method, path, body=None, *, timeout_cap=None):
    try:
        reply = await call(ctx, channel, method, path, AdapterReply, body, timeout_cap=timeout_cap)
    except AdapterFailure as exc:
        raise AgentError(exc.error.code, exc.error.message, exc.error.retryable) from None
    return reply.model_dump()
