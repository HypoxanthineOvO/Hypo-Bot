"""Shared WeChat article fetch helper so inbox and tools stay decoupled (Layer 0)."""
from __future__ import annotations

from urllib.parse import quote, urlencode

from hypo_agent.schema import AgentError, CapabilityCallResult
from hypo_agent.shared.adapter_transport import adapter_call


def path_segment(value: str) -> str:
    if value in ("", ".", "..") or "/" in value or "\\" in value:
        raise AgentError("invalid_request", "会话或消息标识无效")
    return quote(value, safe="")


def _unique_labels(labels):
    seen = {}
    for label in labels:
        seen[label.model_dump_json()] = label
    return list(seen.values())


def article_result(channel, data, labels):
    if not isinstance(data.get("markdown"), str):
        raise AgentError("unavailable", "微信未返回文章正文")
    return CapabilityCallResult(
        status="ok",
        labels=_unique_labels(labels),
        data={
            "channel_id": channel.id,
            "title": data.get("title"),
            "author": data.get("author"),
            "url": data.get("url"),
            "markdown": data["markdown"],
            "account_name": data.get("accountName"),
            "published_at": data.get("publishedAt"),
        },
    )


async def fetch_wechat_article(ctx, channel, message_id, account, conversation, labels):
    params = {"account": account} if account else {}
    if conversation:
        params["conversation_id"] = conversation
    path = f"/v1/wechat/messages/{path_segment(message_id)}/article"
    data = await adapter_call(ctx, channel, "GET", path + "?" + urlencode(params))
    return article_result(channel, data, labels)
