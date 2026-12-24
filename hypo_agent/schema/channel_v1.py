"""Hypo-Channel v1: platform-agnostic channel contract models (Layer 0).

Depends only on the Python standard library and Pydantic.
No imports from core business modules, adapters, or legacy channel schemas.
"""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

PROTOCOL_VERSION = "1.0"
KNOWN_PLATFORMS = frozenset({"qq", "wechat", "feishu", "telegram", "sim"})

Platform = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
AccountRole = Literal["observer", "actor", "hybrid"]
AccountStatus = Literal[
    "live",
    "catchup",
    "initial_import",
    "offline",
    "auth_required",
    "circuit_open",
    "error",
]
ConversationKind = Literal["direct", "group", "channel"]
Direction = Literal["incoming", "outgoing"]
AssetKind = Literal["image", "audio", "video", "file", "sticker"]
AssetStatus = Literal["available", "pending", "failed", "unsupported"]
EventType = Literal[
    "message.created",
    "message.edited",
    "message.recalled",
    "contact.request",
    "reaction",
    "interaction",
    "account.status",
]
WriteStatus = Literal["succeeded", "pending", "failed", "needs_review"]
ExtensionActionName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=3, max_length=128,
                      pattern=r"^[a-z0-9_]+\.[a-z0-9_.-]+$"),
]


class ChannelModel(BaseModel):
    """Strict base model for Hypo-Channel v1 payloads."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class ChannelAccount(ChannelModel):
    platform: Platform
    account_id: str = Field(min_length=1, max_length=128)
    role: AccountRole
    native_self_id: str = Field(min_length=1, max_length=256)
    status: AccountStatus
    display_name: str | None = None
    status_detail: str | None = None


class AccountsResponse(ChannelModel):
    accounts: list[ChannelAccount] = Field(default_factory=list)


class ConversationAddress(ChannelModel):
    platform: Platform
    account_id: str = Field(min_length=1, max_length=128)
    conversation_id: str = Field(min_length=1, max_length=512)
    kind: ConversationKind
    thread_id: str | None = None


class ConversationCard(ChannelModel):
    address: ConversationAddress
    title: str = ""
    human_id: str | None = None
    aliases: list[str] = Field(default_factory=list)
    member_count: int | None = Field(default=None, ge=0)
    last_active_at: datetime | None = None


class ConversationsPage(ChannelModel):
    items: list[ConversationCard] = Field(default_factory=list)
    next_cursor: str | None = None


class ResolveTargetRequest(ChannelModel):
    query: str = Field(min_length=1, max_length=256)
    kind: ConversationKind | None = None
    limit: int = Field(default=10, ge=1, le=100)


class ResolveTargetResponse(ChannelModel):
    status: Literal["matched", "ambiguous", "not_found"]
    address: ConversationAddress | None = None
    candidates: list[ConversationCard] = Field(default_factory=list)


class ExtensionActionSpec(ChannelModel):
    name: ExtensionActionName
    description: str = ""
    effect: Literal["read", "write"] = "read"
    input_schema: dict[str, Any] = Field(default_factory=dict)
    output_schema: dict[str, Any] = Field(default_factory=dict)


class SendCapabilities(ChannelModel):
    text: bool = True
    markdown: bool = False
    image: bool = False
    audio: bool = False
    video: bool = False
    file: bool = False
    sticker: bool = False
    forward: bool = False
    card: bool = False


class MessageCapabilities(ChannelModel):
    edit: bool = False
    recall: bool = False
    react: bool = False
    reply: bool = False
    thread_reply: bool = False


class PresenceCapabilities(ChannelModel):
    typing_indicator: bool = False
    read_receipt: bool = False


class ContactsCapabilities(ChannelModel):
    search: bool = False
    manage_requests: bool = False


class GroupCapabilities(ChannelModel):
    members: bool = False
    manage: bool = False
    announcements: bool = False
    files: bool = False


class ChannelCapabilities(ChannelModel):
    send: SendCapabilities = Field(default_factory=SendCapabilities)
    message: MessageCapabilities = Field(default_factory=MessageCapabilities)
    presence: PresenceCapabilities = Field(default_factory=PresenceCapabilities)
    contacts: ContactsCapabilities = Field(default_factory=ContactsCapabilities)
    group: GroupCapabilities = Field(default_factory=GroupCapabilities)
    extensions: list[ExtensionActionSpec] = Field(default_factory=list)
    max_text_len: int = Field(default=10000, gt=0)
    read_only: bool = False


class AssetMeta(ChannelModel):
    asset_id: str = Field(min_length=1, max_length=256)
    kind: AssetKind
    mime: str | None = None
    size: int | None = Field(default=None, ge=0)
    name: str | None = None
    width: int | None = Field(default=None, ge=1)
    height: int | None = Field(default=None, ge=1)
    original_width: int | None = Field(default=None, ge=1)
    original_height: int | None = Field(default=None, ge=1)
    preview_width: int | None = Field(default=None, ge=1)
    preview_height: int | None = Field(default=None, ge=1)
    original_available: bool = False
    duration_ms: int | None = Field(default=None, ge=0)
    status: AssetStatus = "available"
    transcoded_from: str | None = None


class TextBlock(ChannelModel):
    type: Literal["text"] = "text"
    text: str


class MarkdownBlock(ChannelModel):
    type: Literal["markdown"] = "markdown"
    markdown: str


class MentionBlock(ChannelModel):
    type: Literal["mention"] = "mention"
    scope: Literal["user", "all"]
    user_id: str | None = None
    display_name: str | None = None

    @model_validator(mode="after")
    def validate_scope(self) -> MentionBlock:
        if self.scope == "user" and not self.user_id:
            raise ValueError("mention scope='user' requires user_id")
        return self


class ReplyBlock(ChannelModel):
    type: Literal["reply"] = "reply"
    message_id: str = Field(min_length=1, max_length=512)
    preview_text: str | None = None
    sender_name: str | None = None


class ImageBlock(ChannelModel):
    type: Literal["image"] = "image"
    asset_id: str | None = None
    local_path: str | None = None
    asset: AssetMeta | None = None
    alt: str | None = None


class AudioBlock(ChannelModel):
    type: Literal["audio"] = "audio"
    asset_id: str | None = None
    local_path: str | None = None
    asset: AssetMeta | None = None
    is_voice: bool = False
    duration_ms: int | None = Field(default=None, ge=0)


class VideoBlock(ChannelModel):
    type: Literal["video"] = "video"
    asset_id: str | None = None
    local_path: str | None = None
    asset: AssetMeta | None = None
    duration_ms: int | None = Field(default=None, ge=0)
    thumbnail_asset_id: str | None = None


class FileBlock(ChannelModel):
    type: Literal["file"] = "file"
    asset_id: str | None = None
    local_path: str | None = None
    asset: AssetMeta | None = None
    name: str | None = None
    mime: str | None = None
    size: int | None = Field(default=None, ge=0)


class LinkCardBlock(ChannelModel):
    type: Literal["link_card"] = "link_card"
    url: str = Field(min_length=1)
    title: str = ""
    description: str | None = None
    thumb_asset_id: str | None = None


class EmojiBlock(ChannelModel):
    type: Literal["emoji"] = "emoji"
    code: str = Field(min_length=1, max_length=128)
    label: str | None = None


class StickerBlock(ChannelModel):
    type: Literal["sticker"] = "sticker"
    sticker_id: str | None = None
    pack_id: str | None = None
    asset_id: str | None = None
    local_path: str | None = None
    asset: AssetMeta | None = None
    source: dict[str, Any] | None = None
    label: str | None = None


class CardBlock(ChannelModel):
    type: Literal["card"] = "card"
    title: str | None = None
    body: str | None = None
    actions: list[dict[str, Any]] = Field(default_factory=list)
    data: dict[str, Any] = Field(default_factory=dict)


class ExtensionBlock(ChannelModel):
    type: Literal["extension"] = "extension"
    namespace: str = Field(min_length=1, max_length=64)
    kind: str = Field(min_length=1, max_length=128)
    data: dict[str, Any] = Field(default_factory=dict)


class ForwardItem(ChannelModel):
    sender_id: str | None = None
    sender_name: str | None = None
    timestamp: datetime | None = None
    blocks: list[ContentBlock] = Field(default_factory=list)


class ForwardBlock(ChannelModel):
    type: Literal["forward"] = "forward"
    forward_id: str | None = None
    title: str = ""
    total_count: int = Field(default=0, ge=0)
    truncated: bool = False
    items: list[ForwardItem] | None = None


ContentBlock = Annotated[
    TextBlock
    | MarkdownBlock
    | MentionBlock
    | ReplyBlock
    | ImageBlock
    | AudioBlock
    | VideoBlock
    | FileBlock
    | LinkCardBlock
    | EmojiBlock
    | StickerBlock
    | ForwardBlock
    | CardBlock
    | ExtensionBlock,
    Field(discriminator="type"),
]

ForwardItem.model_rebuild()
ForwardBlock.model_rebuild()


class ContactRequestPayload(ChannelModel):
    request_id: str = Field(min_length=1, max_length=256)
    request_kind: Literal["friend", "group_join", "group_invite"] = "friend"
    version: str | None = None
    requester_id: str = Field(min_length=1, max_length=256)
    requester_name: str | None = None
    message: str | None = None
    source: str | None = None
    target_conversation_id: str | None = None
    state: Literal["pending", "accepted", "rejected", "expired", "ignored"] = "pending"
    metadata: dict[str, Any] = Field(default_factory=dict)


class ContactRequestsPage(ChannelModel):
    items: list[ContactRequestPayload] = Field(default_factory=list)
    next_cursor: str | None = None


class ChannelEvent(ChannelModel):
    cursor: str = Field(min_length=1)
    event_id: str = Field(min_length=1, max_length=256)
    type: EventType
    platform: Platform
    account_id: str = Field(min_length=1, max_length=128)
    occurred_at: datetime
    address: ConversationAddress | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    contact_request: ContactRequestPayload | None = None


class EventsPage(ChannelModel):
    events: list[ChannelEvent] = Field(default_factory=list)
    next_cursor: str | None = None
    has_more: bool = False


class AckRequest(ChannelModel):
    cursor: str = Field(min_length=1)


class GapError(ChannelModel):
    code: Literal["gap"] = "gap"
    message: str = "cursor out of retention window"
    oldest_cursor: str | None = None
    latest_cursor: str | None = None


class ReceiptError(ChannelModel):
    code: str = Field(min_length=1)
    message: str = ""
    retryable: bool = False


class WriteReceipt(ChannelModel):
    idempotency_key: str = Field(min_length=1, max_length=256)
    status: WriteStatus
    task_id: str | None = None
    message_id: str | None = None
    result: dict[str, Any] | None = None
    error: ReceiptError | None = None


class SendMessageRequest(ChannelModel):
    conversation_id: str = Field(min_length=1, max_length=512)
    kind: ConversationKind = "direct"
    thread_id: str | None = None
    blocks: list[ContentBlock] = Field(min_length=1)
    wait_ms: int = Field(default=3000, ge=0, le=30000)


class ExtensionActionRequest(ChannelModel):
    args: dict[str, Any] = Field(default_factory=dict)
    wait_ms: int = Field(default=3000, ge=0, le=30000)


class TypingRequest(ChannelModel):
    active: bool = True
    mode: Literal["typing", "recording"] = "typing"
    wait_ms: int = Field(default=2000, ge=0, le=10000)


class ContactRequestDecision(ChannelModel):
    decision: Literal["accept", "reject", "ignore"]
    expected_version: str | None = None
    reason: str | None = None
    wait_ms: int = Field(default=3000, ge=0, le=30000)
