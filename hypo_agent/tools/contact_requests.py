"""查看与通过助手微信的好友申请。"""
from typing import Literal
from urllib.parse import quote, urlencode

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, model_validator

from hypo_agent.shared.wechat_social import Privacy
from hypo_agent.outbound.transport import AdapterFailure, call
from hypo_agent.schema import AgentError, Capability, CapabilityCallResult, Model, Transport
from .attachments import attachment_adapter

LIST_ID = "wechat.contact_requests.list"
ACCEPT_ID = "wechat.contact_requests.accept"
ID_SCHEMA = {"type": "string", "minLength": 1, "maxLength": 200}

LIST_CAPABILITY = Capability(
    id=LIST_ID, title="查看微信好友申请",
    description="默认查助手微信收到的可处理申请。用 next_cursor 翻页，或单传 request_id 查详情与版本，"
                "单传 operation_id 查微信异步操作进度。",
    input_schema={"type": "object", "additionalProperties": False, "properties": {
        "request_id": ID_SCHEMA, "operation_id": ID_SCHEMA, "channel_id": ID_SCHEMA,
        "search": {"type": "string"}, "cursor": {"type": "string", "minLength": 1},
        "direction": {"type": "string", "enum": ["incoming", "outgoing"]},
        "actionable": {"type": "boolean"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 200}}},
    output_schema={"type": "object"}, effect="read", gate="free", transport=Transport(type="http"))
ACCEPT_CAPABILITY = Capability(
    id=ACCEPT_ID, title="通过微信好友申请",
    description="按 request_id 和最新详情里的 expected_version 通过好友申请。"
                "工具成功只表示收到操作结果。final=false 时按 operation_id 查进度，state=succeeded 才表示通过。"
                "版本变更须重新查询，幂等冲突须核对原操作。",
    input_schema={"type": "object", "additionalProperties": False, "required": ["request_id", "expected_version"],
                  "properties": {"request_id": ID_SCHEMA, "expected_version": ID_SCHEMA, "channel_id": ID_SCHEMA,
                                 "privacy": Privacy.model_json_schema()}},
    output_schema={"type": "object"}, effect="act", gate="free", transport=Transport(type="http"))
CAPABILITIES = {LIST_ID: LIST_CAPABILITY, ACCEPT_ID: ACCEPT_CAPABILITY}


class ListArgs(Model):
    request_id: str | None = Field(default=None, min_length=1, max_length=200)
    channel_id: str | None = Field(default=None, min_length=1, max_length=200)
    operation_id: str | None = Field(default=None, min_length=1, max_length=200)
    direction: Literal["incoming", "outgoing"] = "incoming"
    actionable: StrictBool = True
    search: str | None = None
    cursor: str | None = Field(default=None, min_length=1)
    limit: int = Field(default=50, ge=1, le=200)

    @model_validator(mode="after")
    def one_lookup(self):
        if self.request_id and self.operation_id:
            raise ValueError("request_id 与 operation_id 不能同时使用")
        return self


class AcceptArgs(Model):
    privacy: Privacy | None = None
    request_id: str = Field(min_length=1, max_length=200)
    expected_version: str = Field(min_length=1, max_length=200)
    channel_id: str | None = Field(default=None, min_length=1, max_length=200)


class AdapterReply(BaseModel):
    model_config = ConfigDict(extra="allow")


def is_primary_director(node) -> bool:
    from hypo_agent.nodes import is_lane
    return node.kind == "director" and not is_lane(node)


def wechat_channel(ctx, channel_id=None):
    channels = [channel for channel in ctx.config.current.channels.channels
                if channel.enabled and channel.kind == "real" and channel.seen_from == "assistant"
                and attachment_adapter(channel, ctx) == "wechat"
                and (channel_id is None or channel.id == channel_id)]
    if len(channels) != 1:
        raise AgentError("not_found" if not channels else "invalid_request",
                         "没有可用的助手微信渠道" if not channels else "有多个助手微信渠道，请指定 channel_id")
    return channels[0]


async def adapter_call(ctx, channel, method, path, body=None, *, timeout_cap=None):
    try:
        reply = await call(ctx, channel, method, path, AdapterReply, body, timeout_cap=timeout_cap)
    except AdapterFailure as exc:
        raise AgentError(exc.error.code, exc.error.message, exc.error.retryable) from None
    return reply.model_dump()


async def run(ctx, node, delivery, capability_id, arguments):
    try:
        args = (ListArgs if capability_id == LIST_ID else AcceptArgs).model_validate(arguments)
    except ValidationError:
        raise AgentError("invalid_request", "好友申请参数不符合登记的格式") from None
    channel = wechat_channel(ctx, args.channel_id)
    if capability_id == LIST_ID:
        if args.operation_id:
            data = await adapter_call(ctx, channel, "GET", "/v1/operations/" + quote(args.operation_id, safe=""))
        elif args.request_id:
            data = await adapter_call(ctx, channel, "GET", "/v1/contact-requests/" + quote(args.request_id, safe=""))
        else:
            params = {"direction": args.direction, "actionable": str(args.actionable).lower(), "limit": args.limit}
            if args.search is not None:
                params["search"] = args.search
            if args.cursor:
                params["cursor"] = args.cursor
            data = await adapter_call(ctx, channel, "GET", "/v1/contact-requests?" + urlencode(params))
        return CapabilityCallResult(status="ok", data={"channel_id": channel.id, **data})
    if ctx.gate.dry_run(dlv_id=delivery.id):
        return CapabilityCallResult(status="ok", data={
            "dry_run": True, "channel_id": channel.id, "request_id": args.request_id,
            "expected_version": args.expected_version})
    body = {"expectedVersion": args.expected_version}
    if args.privacy:
        body["privacy"] = args.privacy.model_dump(by_alias=True)
    data = await adapter_call(ctx, channel, "POST",
                              f"/v1/contact-requests/{quote(args.request_id, safe='')}/accept", body)
    ctx.log(delivery.trace_id, "X1", "capability", "已提交通过微信好友申请",
            refs={"node_id": node.id, "dlv_id": delivery.id},
            detail={"capability_id": ACCEPT_ID, "channel_id": channel.id, "request_id": args.request_id,
                    "expected_version": args.expected_version,
                    "operation_state": (data.get("operation") or {}).get("state")})
    return CapabilityCallResult(status="ok", data={"channel_id": channel.id, **data})
