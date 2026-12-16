"""通信总机的 HTTP 模型。"""
from ipaddress import ip_address, ip_network
from typing import Any, Literal

import httpx
from pydantic import Field, PrivateAttr, model_validator

from hypo_agent.schema.base import Model, Time

Mode = Literal["notify", "ask", "choose"]
InquiryStatus = Literal["sent", "waiting_reply", "answered", "timed_out", "cancelled"]
OnTimeout = Literal["notify_owner", "expire"]
CLOSED = frozenset({"sent", "answered", "timed_out", "cancelled"})
PRIVATE_NETWORKS = tuple(map(ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")))


class CallerInfo(Model):
    harness: str = Field(min_length=1, max_length=100)
    session_id: str | None = Field(default=None, max_length=500)
    title: str | None = Field(default=None, max_length=500)


def webhook_url(value: str) -> httpx.URL:
    """只接受回环或私网 IP，避免解析结果变化和代理转发。"""
    try:
        url = httpx.URL(value)
        if (url.scheme not in ("http", "https") or not url.host or url.userinfo
                or "@" in url.netloc.decode() or url.query or url.fragment or url.port == 0
                or "%" in url.host):
            raise ValueError
        if url.host == "localhost":
            return url.copy_with(host="127.0.0.1")
        address = ip_address(url.host)
        if address.is_loopback or any(address in network for network in PRIVATE_NETWORKS):
            return url
    except (httpx.InvalidURL, ValueError):
        pass
    raise ValueError("Webhook 需使用无凭据、无查询参数的本机或私网 IP HTTP 地址")


class ReturnTarget(Model):
    kind: Literal["dsh_session", "wait", "webhook", "none"] = "wait"
    session_id: str | None = Field(default=None, max_length=500)
    webhook_url: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def valid_webhook(self):
        if self.kind == "webhook" and not self.webhook_url:
            raise ValueError("Webhook 回流须填写 webhook_url")
        if self.webhook_url:
            webhook_url(self.webhook_url)
        return self


class NoticeHandle(Model):
    channel_id: str
    place_key: str | None = None
    snd_id: str | None = None
    message_id: str | None = None
    thread_id: str | None = None
    chat_id: str | None = None
    cleaned: bool = False


class CommsAskRequest(Model):
    to: str = Field(min_length=1, max_length=500)
    mode: Mode = "ask"
    text: str = Field(min_length=1, max_length=8000)
    intent: str | None = Field(default=None, max_length=2000)
    context: str | None = Field(default=None, max_length=8000)
    expected_answer: str | None = Field(default=None, max_length=1000)
    options: list[str] = Field(default_factory=list, max_length=20)
    verbatim: bool = False
    thread_id: str | None = Field(default=None, max_length=200)
    caller: CallerInfo
    return_to: ReturnTarget = Field(default_factory=ReturnTarget)
    ttl_s: int = Field(default=86400, gt=0)
    on_timeout: OnTimeout = "notify_owner"
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=500)

    @model_validator(mode="after")
    def valid_question(self):
        if not self.text.strip() or not self.to.strip():
            raise ValueError("目标和消息正文不能为空")
        if self.mode == "choose" and len(self.options) < 2:
            raise ValueError("选择题至少需要两个选项")
        if (any(not item.strip() or len(item) > 500 for item in self.options)
                or len(set(self.options)) != len(self.options)):
            raise ValueError("选项须互不相同且长度为 1 至 500 字符")
        return self


class Inquiry(CommsAskRequest):
    id: str
    resolved_place_key: str
    resolved_channel: str
    status: InquiryStatus
    notices: list[NoticeHandle] = Field(default_factory=list)
    answer_text: str | None = None
    answer_choice: str | None = None
    answer_via: str | None = None
    answered_at: Time | None = None
    delivered_to_caller: bool = False
    delivery_error: str | None = None
    fallback_notified: bool = False
    created_at: Time
    updated_at: Time
    _duplicate: bool = PrivateAttr(default=False)

    @property
    def duplicate(self):
        return self._duplicate


class CommsAskResponse(Model):
    inquiry: Inquiry
    duplicate: bool = False


class CommsUpdateRequest(Model):
    text: str | None = Field(default=None, min_length=1, max_length=8000)
    intent: str | None = Field(default=None, max_length=2000)
    context: str | None = Field(default=None, max_length=8000)
    expected_answer: str | None = Field(default=None, max_length=1000)


class CommsCancelRequest(Model):
    reason: str | None = Field(default=None, max_length=1000)


class CommsAnswerRequest(Model):
    answer_text: str = Field(default="", max_length=8000)
    answer_choice: str | None = Field(default=None, min_length=1, max_length=500)
    via: str = Field(default="console", min_length=1, max_length=100)
    source_handle: NoticeHandle | None = None

    @model_validator(mode="after")
    def has_answer(self):
        if not self.answer_text.strip() and not (self.answer_choice or "").strip():
            raise ValueError("须填写答复或选项")
        return self


class CommsDirectSendNotice(Model):
    caller: CallerInfo
    to: str = Field(min_length=1, max_length=500)
    text: str = Field(min_length=1, max_length=8000)
    reason: str = Field(min_length=1, max_length=2000)
    message_id: str | None = Field(default=None, max_length=500)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=500)


class CommsDirectSendResponse(Model):
    snd_id: str
    resolved_place_key: str
    duplicate: bool = False


class CommsListResponse(Model):
    inquiries: list[Inquiry]
    total: int
    limit: int
    offset: int


MemoryKind = Literal["object", "person", "guide", "quote", "knowledge", "owner_state", "issue"]


class MemorySearchItem(Model):
    kind: MemoryKind
    id: str
    title: str
    snippet: str
    labels: list[str] = Field(default_factory=list)
    updated_at: str | None = None


class MemorySearchResponse(Model):
    items: list[MemorySearchItem]
    total: int


class MemoryReadResponse(Model):
    kind: MemoryKind
    id: str
    title: str
    data: dict[str, Any]
    labels: list[str] = Field(default_factory=list)
