"""Symmetric bidirectional conversion between Hypo-Channel v1 blocks and Core events/sends."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from hypo_agent.schema import AdapterSend, Place, RawContent, RawEvent, Sender
from hypo_agent.schema.channel_v1 import (
    AudioBlock,
    ChannelCapabilities,
    ChannelEvent,
    ContentBlock,
    ExtensionBlock,
    FileBlock,
    ForwardBlock,
    ImageBlock,
    LinkCardBlock,
    MentionBlock,
    ReplyBlock,
    SendMessageRequest,
    StickerBlock,
    TextBlock,
    VideoBlock,
)
from hypo_agent.shared.media import preview_size_notice

_BLOCKS_ADAPTER = TypeAdapter(list[ContentBlock])


def _asset_placeholder(label: str, asset_id: str | None, meta_dict: dict[str, Any] | None = None) -> str:
    if meta_dict:
        ow = meta_dict.get("original_width") or meta_dict.get("width")
        oh = meta_dict.get("original_height") or meta_dict.get("height")
        pw = meta_dict.get("preview_width") or ow
        ph = meta_dict.get("preview_height") or oh
        if ow and oh and pw and ph:
            notice = preview_size_notice(int(ow), int(oh), int(pw), int(ph))
            ref = f"，asset_id={asset_id}" if asset_id else ""
            return f"[{label}{ref}，{notice}]"
    return f"[{label}，asset_id={asset_id}]" if asset_id else f"[{label}]"


def _flatten_blocks(
    blocks: list[ContentBlock],
    *,
    binding,
    fetched_assets: dict[str, RawContent],
    self_ids: set[str],
    owner_ids: set[str],
    pending_assets: list[str],
    asset_ids: list[str],
    asset_dimensions: dict[str, dict[str, Any]],
    asset_paths: dict[str, str],
    preview_only_assets: set[str],
    forward_ids: list[str],
    extensions: list[dict[str, Any]],
    depth: int = 0,
) -> tuple[list[RawContent], str | None, bool, bool]:
    contents: list[RawContent] = []
    reply_to: str | None = None
    mentions_assistant = False
    mentions_owner = False

    def push_text(text: str) -> None:
        if text:
            contents.append(RawContent(type="text", text=text))

    for block in blocks:
        kind = block.type
        if kind == "text":
            push_text(block.text)
        elif kind == "markdown":
            push_text(block.markdown)
        elif kind == "mention":
            if block.scope == "all":
                mentions_assistant = True
                push_text("@全体成员")
            else:
                if block.user_id and block.user_id in self_ids:
                    mentions_assistant = True
                if block.user_id and block.user_id in owner_ids:
                    mentions_owner = True
                push_text(f"@{block.display_name or block.user_id}")
        elif kind == "reply":
            if reply_to is None:
                reply_to = block.message_id
            if block.preview_text:
                who = f"{block.sender_name}: " if block.sender_name else ""
                push_text(f"[引用 {who}{block.preview_text}]")
        elif kind in ("image", "sticker"):
            asset_id = block.asset_id
            asset_meta = getattr(block, "asset", None)
            meta_dict = asset_meta.model_dump(mode="json", exclude_none=True) if asset_meta else None
            if asset_id:
                asset_ids.append(asset_id)
                if meta_dict:
                    asset_dimensions[asset_id] = {
                        k: meta_dict[k]
                        for k in ("original_width", "original_height", "preview_width", "preview_height", "original_available")
                        if k in meta_dict
                    }
            if asset_id and asset_id in fetched_assets:
                fetched_part = fetched_assets[asset_id]
                contents.append(fetched_part)
                if fetched_part.path:
                    asset_paths[fetched_part.path] = asset_id
                if asset_id in preview_only_assets:
                    asset_dimensions.setdefault(asset_id, {})["preview_only"] = True
                if kind == "image" and meta_dict:
                    ow, oh = meta_dict.get("original_width"), meta_dict.get("original_height")
                    pw, ph = meta_dict.get("preview_width"), meta_dict.get("preview_height")
                    if ow and oh and pw and ph and (ow, oh) != (pw, ph):
                        push_text(f"[{preview_size_notice(ow, oh, pw, ph)}]")
            else:
                if asset_id and (asset_meta is None or asset_meta.status == "pending"):
                    pending_assets.append(asset_id)
                label = f"表情:{block.label or block.sticker_id or 'sticker'}" if kind == "sticker" else (block.alt or "图片")
                push_text(_asset_placeholder(label, asset_id, meta_dict))
        elif kind == "audio":
            asset_id = block.asset_id
            asset_meta = block.asset
            if asset_id:
                asset_ids.append(asset_id)
            if asset_id and asset_id in fetched_assets:
                part = fetched_assets[asset_id]
                if part.path:
                    asset_paths[part.path] = asset_id
                contents.append(part if part.type == "voice" else part.model_copy(update={"type": "voice"}))
            else:
                if asset_id and (asset_meta is None or asset_meta.status == "pending"):
                    pending_assets.append(asset_id)
                dur = f" {block.duration_ms}ms" if block.duration_ms is not None else ""
                push_text(_asset_placeholder(f"语音{dur}", asset_id))
        elif kind in ("video", "file"):
            asset_id = block.asset_id
            asset_meta = block.asset
            if asset_id:
                asset_ids.append(asset_id)
            if asset_id and asset_id in fetched_assets:
                fetched_part = fetched_assets[asset_id]
                if fetched_part.path:
                    asset_paths[fetched_part.path] = asset_id
                contents.append(fetched_part)
            else:
                if asset_id and (asset_meta is None or asset_meta.status == "pending"):
                    pending_assets.append(asset_id)
                name = getattr(block, "name", None) or ("视频" if kind == "video" else "文件")
                push_text(_asset_placeholder(name, asset_id))
        elif kind == "link_card":
            desc = f" - {block.description}" if block.description else ""
            title = block.title or block.url
            push_text(f"[{title}]({block.url}){desc}")
        elif kind == "emoji":
            push_text(f"[{block.label or block.code}]")
        elif kind == "forward":
            if block.forward_id:
                forward_ids.append(block.forward_id)
            title = block.title or "聊天记录"
            header = f"[合并转发：{title}，共{block.total_count}条"
            if block.truncated:
                ref = f"，可按 forward_id={block.forward_id} 展开" if block.forward_id else ""
                header += f"，已截断{ref}"
            header += "]"
            push_text(header)
            if block.items and depth < 4:
                for item in block.items:
                    sub_contents, _, sub_ma, sub_mo = _flatten_blocks(
                        item.blocks,
                        binding=binding,
                        fetched_assets=fetched_assets,
                        self_ids=self_ids,
                        owner_ids=owner_ids,
                        pending_assets=pending_assets,
                        asset_ids=asset_ids,
                        asset_dimensions=asset_dimensions,
                        asset_paths=asset_paths,
                        preview_only_assets=preview_only_assets,
                        forward_ids=forward_ids,
                        extensions=extensions,
                        depth=depth + 1,
                    )
                    mentions_assistant = mentions_assistant or sub_ma
                    mentions_owner = mentions_owner or sub_mo
                    who = item.sender_name or item.sender_id or "成员"
                    inline_texts = [part.text for part in sub_contents if part.type == "text" and part.text]
                    if inline_texts:
                        push_text(f"  - {who}: {' '.join(inline_texts)}")
                    for part in sub_contents:
                        if part.type != "text":
                            contents.append(part)
        elif kind == "card":
            parts = [p for p in (block.title, block.body) if p]
            if block.actions:
                names = [str(a.get("label") or a.get("title") or a.get("id") or "动作") for a in block.actions if isinstance(a, dict)]
                if names:
                    parts.append(f"操作: {' / '.join(names)}")
            push_text(f"[卡片] {' | '.join(parts)}" if parts else "[卡片]")
        elif kind == "extension":
            extensions.append({"namespace": block.namespace, "kind": block.kind, "data": block.data})
            push_text(f"[{block.namespace}.{block.kind}]")

    return contents, reply_to, mentions_assistant, mentions_owner


def extract_event_blocks(event: ChannelEvent) -> list[ContentBlock]:
    raw_blocks = event.payload.get("blocks")
    if not isinstance(raw_blocks, list):
        return []
    return _BLOCKS_ADAPTER.validate_python(raw_blocks)


def collect_asset_ids(blocks: list[ContentBlock], *, only_pending: bool = False) -> list[str]:
    result: list[str] = []

    def visit(items: list[ContentBlock], depth: int = 0) -> None:
        if depth > 4:
            return
        for block in items:
            if block.type in ("image", "audio", "video", "file", "sticker"):
                asset_id = block.asset_id
                if not asset_id:
                    continue
                meta = getattr(block, "asset", None)
                status = meta.status if meta is not None else "available"
                if only_pending and status != "pending":
                    continue
                if not only_pending and status in ("failed", "unsupported"):
                    continue
                result.append(asset_id)
            elif block.type == "forward" and block.items:
                for item in block.items:
                    visit(item.blocks, depth + 1)

    visit(blocks)
    return list(dict.fromkeys(result))


def channel_event_to_raw_event(
    event: ChannelEvent,
    binding,
    *,
    fetched_assets: dict[str, RawContent] | None = None,
    preview_only_assets: set[str] | None = None,
    native_self_id: str | None = None,
    account_role: str | None = None,
) -> tuple[RawEvent | None, list[str]]:
    """Convert a ``ChannelEvent`` into a Core ``RawEvent`` and list of pending ``asset_id``s."""
    if event.type == "account.status":
        return None, []
    fetched = fetched_assets or {}
    self_id = native_self_id or binding.native_self_id or binding.account_id
    role = account_role or binding.role
    seen_from = "owner" if role == "observer" else "assistant"
    self_ids = {self_id, *binding.assistant_accounts}
    owner_ids = set(binding.owner_accounts)

    addr = event.address
    conv_id = addr.conversation_id if addr else str(event.payload.get("conversation_id") or "")
    conv_kind = "group" if addr and addr.kind in ("group", "channel") else "direct"
    title = str(event.payload.get("conversation_title") or conv_id or binding.channel_id)
    place = Place(id=conv_id or binding.channel_id, kind=conv_kind, title=title)

    common_meta: dict[str, Any] = {
        "channel_v1": {
            "platform": event.platform,
            "account_id": event.account_id,
            "role": role,
            "native_self_id": self_id,
            "event_type": event.type,
            "event_id": event.event_id,
            "thread_id": addr.thread_id if addr else None,
            "conversation_kind": addr.kind if addr else conv_kind,
        }
    }

    if event.type == "contact.request":
        req = event.contact_request
        if req is None:
            return None, []
        req_dict = req.model_dump(mode="json", exclude_none=True)
        common_meta["contact_request"] = req_dict
        sender = Sender(account=req.requester_id, display_name=req.requester_name or req.requester_id)
        text = f"[联系人申请({req.request_kind})：{req.requester_name or req.requester_id}] {req.message or ''}".strip()
        raw = RawEvent(
            dedup_key=f"{binding.channel_id}:contact-request:{req.request_id}:{req.version or event.event_id}",
            occurred_at=event.occurred_at,
            seen_from=seen_from,
            from_self=False,
            place=Place(id=req.target_conversation_id or req.requester_id, kind="group" if req.target_conversation_id else "direct", title=req.requester_name or req.requester_id),
            sender=sender,
            content=[RawContent(type="text", text=text)],
            passive_system=True,
            metadata=common_meta,
        )
        return raw, []

    message_id = str(event.payload.get("message_id") or event.event_id)
    sender_id = str(event.payload.get("sender_id") or "")
    sender_name = str(event.payload.get("sender_name") or sender_id or "未知")
    direction = event.payload.get("direction", "incoming")
    from_self = direction == "outgoing" or (bool(sender_id) and sender_id == self_id)
    sender = Sender(account=sender_id or (self_id if from_self else "unknown"), display_name=sender_name)

    if event.type == "message.recalled":
        common_meta["recall_of"] = message_id
        raw = RawEvent(
            dedup_key=f"{binding.channel_id}:{message_id}:recall",
            occurred_at=event.occurred_at,
            seen_from=seen_from,
            from_self=from_self,
            place=place,
            sender=sender,
            content=[RawContent(type="text", text=f"[已撤回消息 {message_id}]")],
            reply_to=message_id,
            passive_system=True,
            metadata=common_meta,
        )
        return raw, []

    if event.type == "reaction":
        emoji = str(event.payload.get("emoji") or event.payload.get("code") or "")
        common_meta["reaction"] = event.payload
        raw = RawEvent(
            dedup_key=f"{binding.channel_id}:reaction:{event.event_id}",
            occurred_at=event.occurred_at,
            seen_from=seen_from,
            from_self=from_self,
            place=place,
            sender=sender,
            content=[RawContent(type="text", text=f"[表态 {emoji}]".strip())],
            reply_to=message_id if event.payload.get("message_id") else None,
            passive_system=True,
            metadata=common_meta,
        )
        return raw, []

    if event.type == "interaction":
        common_meta["interaction"] = event.payload
        action = str(event.payload.get("action") or event.payload.get("value") or event.event_id)
        raw = RawEvent(
            dedup_key=f"{binding.channel_id}:interaction:{event.event_id}",
            occurred_at=event.occurred_at,
            seen_from=seen_from,
            from_self=from_self,
            place=place,
            sender=sender,
            content=[RawContent(type="text", text=f"[卡片交互：{action}]")],
            reply_to=message_id if event.payload.get("message_id") else None,
            metadata=common_meta,
        )
        return raw, []

    blocks = extract_event_blocks(event)
    pending_assets: list[str] = []
    asset_ids: list[str] = []
    asset_dimensions: dict[str, dict[str, Any]] = {}
    asset_paths: dict[str, str] = {}
    preview_only = set(preview_only_assets or ())
    forward_ids: list[str] = []
    extensions: list[dict[str, Any]] = []
    contents, reply_to, mentions_assistant, mentions_owner = _flatten_blocks(
        blocks,
        binding=binding,
        fetched_assets=fetched,
        self_ids=self_ids,
        owner_ids=owner_ids,
        pending_assets=pending_assets,
        asset_ids=asset_ids,
        asset_dimensions=asset_dimensions,
        asset_paths=asset_paths,
        preview_only_assets=preview_only,
        forward_ids=forward_ids,
        extensions=extensions,
    )
    if not contents:
        contents = [RawContent(type="text", text="")]
    if event.payload.get("reply_to") and reply_to is None:
        reply_to = str(event.payload["reply_to"])
    if asset_ids:
        common_meta["channel_v1"]["asset_ids"] = list(dict.fromkeys(asset_ids))
    if asset_dimensions:
        common_meta["channel_v1"]["asset_dimensions"] = asset_dimensions
    if asset_paths:
        common_meta["channel_v1"]["asset_paths"] = asset_paths
    if forward_ids:
        common_meta["channel_v1"]["forward_ids"] = list(dict.fromkeys(forward_ids))
    if extensions:
        common_meta["channel_v1"]["extensions"] = extensions
    if event.type == "message.edited":
        common_meta["edit_of"] = message_id
        dedup_key = f"{binding.channel_id}:{message_id}:edit:{event.event_id}"
    else:
        dedup_key = f"{binding.channel_id}:{message_id}"
    if from_self and role == "observer" and binding.assistant_accounts:
        common_meta["from_assistant"] = sender_id in binding.assistant_accounts

    raw = RawEvent(
        dedup_key=dedup_key,
        occurred_at=event.occurred_at,
        seen_from=seen_from,
        from_self=from_self,
        place=place,
        sender=sender,
        content=contents,
        mentions_assistant=mentions_assistant,
        mentions_owner=mentions_owner,
        reply_to=reply_to,
        metadata=common_meta,
    )
    return raw, list(dict.fromkeys(pending_assets))


def infer_conversation_target(place_id: str, *, topic: str | None = None) -> tuple[str, str, str | None]:
    if place_id.startswith("group:"):
        return place_id.removeprefix("group:"), "group", topic
    if place_id.startswith("channel:"):
        return place_id.removeprefix("channel:"), "channel", topic
    if place_id.endswith("@chatroom"):
        return place_id, "group", topic
    return place_id, "direct", topic


def adapter_send_to_channel_request(
    body: AdapterSend,
    *,
    core_files_dir: Path | None = None,
    wait_ms: int = 3000,
    capabilities: ChannelCapabilities | None = None,
    resolved_target: tuple[str, str, str | None] | None = None,
) -> SendMessageRequest:
    """Convert Core ``AdapterSend`` into a ``Hypo-Channel v1`` ``SendMessageRequest``."""
    conversation_id, kind, thread_id = (
        resolved_target if resolved_target is not None else infer_conversation_target(body.place_id, topic=body.topic)
    )
    blocks: list[ContentBlock] = []

    if body.reply_to is not None:
        ref = body.reply_to
        if isinstance(ref, str):
            blocks.append(ReplyBlock(message_id=ref))
        elif isinstance(ref, dict):
            mid = ref.get("messageId") or ref.get("message_id") or ref.get("id")
            if mid:
                blocks.append(ReplyBlock(
                    message_id=str(mid),
                    preview_text=ref.get("preview_text") or ref.get("text"),
                    sender_name=ref.get("sender_name"),
                ))

    if body.mentions is not None:
        if isinstance(body.mentions, list):
            for user_id in body.mentions:
                if str(user_id).strip():
                    blocks.append(MentionBlock(scope="user", user_id=str(user_id).strip()))
        elif isinstance(body.mentions, dict):
            if body.mentions.get("all"):
                blocks.append(MentionBlock(scope="all"))
            for user_id in body.mentions.get("userIds") or body.mentions.get("user_ids") or ():
                if str(user_id).strip():
                    blocks.append(MentionBlock(scope="user", user_id=str(user_id).strip()))

    def resolved_path(part) -> str | None:
        if part.local_path:
            return part.local_path
        if part.path and core_files_dir is not None:
            return str((Path(core_files_dir) / part.path).resolve())
        return part.path

    for part in body.content:
        if part.type == "text":
            blocks.append(TextBlock(text=part.text or ""))
        elif part.type == "sticker":
            source_dict = part.source.model_dump(mode="json") if part.source is not None else None
            blocks.append(StickerBlock(
                sticker_id=part.sticker_id or (getattr(part.source, "stickerId", None) if part.source else None),
                pack_id=getattr(part.source, "packId", None) if part.source else None,
                local_path=resolved_path(part),
                source=source_dict,
            ))
        elif part.type == "link":
            link = getattr(part, "link", None)
            url = (link.url if link is not None else None) or part.text or ""
            title = (link.title if link is not None else None) or url
            description = link.description if link is not None else None
            if capabilities is not None and not capabilities.send.card:
                desc = f" - {description}" if description else ""
                label = f"{title}：{url}{desc}" if title and title != url else f"{url}{desc}"
                blocks.append(TextBlock(text=label))
            else:
                blocks.append(LinkCardBlock(url=url, title=title, description=description))
        elif part.type == "file":
            mime = (part.mime or "").lower()
            path = resolved_path(part)
            if part.as_file:
                blocks.append(FileBlock(local_path=path, name=part.name, mime=part.mime, size=part.size))
            elif mime.startswith("image/"):
                blocks.append(ImageBlock(local_path=path, alt=part.name))
            elif mime.startswith("video/"):
                blocks.append(VideoBlock(local_path=path, duration_ms=getattr(part, "duration_ms", None)))
            elif mime.startswith("audio/") or getattr(part, "as_voice", False):
                blocks.append(AudioBlock(local_path=path, is_voice=bool(getattr(part, "as_voice", False))))
            else:
                blocks.append(FileBlock(local_path=path, name=part.name, mime=part.mime, size=part.size))
        else:
            extra = {k: v for k, v in part.model_dump(exclude_none=True).items() if k != "type"}
            blocks.append(ExtensionBlock(namespace="core", kind=part.type, data=extra))

    if not blocks:
        blocks.append(TextBlock(text=""))
    return SendMessageRequest(
        conversation_id=conversation_id,
        kind=kind,
        thread_id=thread_id,
        blocks=blocks,
        wait_ms=wait_ms,
    )
