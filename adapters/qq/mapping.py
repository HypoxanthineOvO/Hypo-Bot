"""把 Hypo-QQ 的消息和撤回事件转成核心的原始事件。

结构化 mentions 读取 users、userIds 或 uids 中的 ID，以及 self、all 标记。
place.id 保留 Hypo-QQ 的 conversationId（group:<群号> 或 c2c:<uid>）原样。
"""
import hashlib
import json
import re
import unicodedata
from datetime import datetime, timezone
from adapters.kit.media import MEDIA_KINDS, clean_filename
from hypo_agent.schema import Place, RawContent, RawEvent, Sender
from hypo_agent.shared.text_budget import INBOUND_MAX_CHARS, fit_text

OUTGOING = {"out", "outgoing", "send", "sent"}
ELEMENT_TYPES = {
    1: "text", 2: "image", 3: "file", 4: "voice", 5: "video", 6: "sticker", 7: "reply",
    8: "gray_tip", 9: "red_packet", 10: "ark", 11: "sticker", 12: "live_gift",
    13: "struct_long_msg", 14: "markdown", 15: "sticker", 16: "forward", 17: "markdown_button",
    18: "av_record", 21: "live", 26: "location",
}
DETAIL_LABELS = {
    "red_packet": "红包", "markdown_button": "交互卡片", "live": "直播/通话卡片",
    "live_gift": "礼物", "av_record": "通话记录", "location": "位置",
    "feed": "动态", "tofu_record": "记录", "activity": "活动", "task_top_msg": "置顶任务",
    "recommended_msg": "推荐消息", "action_bar": "操作栏", "unsupported": "暂不支持的消息",
}
MEDIA_LABELS = {"image": "图片", "file": "文件", "voice": "语音", "video": "视频", "sticker": "表情"}
CARD_TYPES = ("forward", "ark")
KIND_ALIASES = {"system": "gray_tip", "link": "ark", "share_location": "location",
                "face": "sticker", "market_face": "sticker", "qface": "sticker", "marketface": "sticker"}
TEXT_TYPES = {"text", "markdown"}
NORMAL_ELEMENT_TYPES = (TEXT_TYPES | MEDIA_KINDS | DETAIL_LABELS.keys() | set(CARD_TYPES)
                        | {"struct_long_msg"})
KNOWN_TYPES = NORMAL_ELEMENT_TYPES | {"reply", "gray_tip"}
RECALL_NOTICE = "[撤回了一条消息]"
REPLY_NOTICE = "[引用回复]"
SYSTEM_PREFIX = "[系统提示："


def mentioned_ids(message) -> set[str]:
    mentions = message.get("mentions") or {}
    if not isinstance(mentions, dict):
        return set()
    ids = []
    for key in ("users", "userIds", "uids"):
        value = mentions.get(key)
        if isinstance(value, list):
            ids.extend(str(item.get("id") if isinstance(item, dict) else item) for item in value)
    return {i for i in ids if i}


def _object(value):
    return value if isinstance(value, dict) else {}


def _string(value):
    return value if isinstance(value, str) else ""


def _segments(message, metadata):
    for part in (metadata, message):
        for field in ("segments", "elements"):
            value = part.get(field)
            if isinstance(value, list) and value:
                return [element for element in value if isinstance(element, dict)]
    return []


def _element_type(part):
    element = _string(part.get("elementType"))
    element = KIND_ALIASES.get(element, element)
    raw = ELEMENT_TYPES.get(part["rawType"]) if type(part.get("rawType")) is int else None
    kind = _string(part.get("kind"))
    return element if element in KNOWN_TYPES else raw or KIND_ALIASES.get(kind, kind) or element


def message_media(message):
    parts = (message, *_segments(message, _object(message.get("metadata"))))
    return {kind for part in parts for kind in (_element_type(part), _string(part.get("kind")))
            if kind in MEDIA_KINDS}


def _system_type(message, metadata, segments):
    kind = message.get("kind")
    if kind == "recall" or metadata.get("systemEvent") == "recall":
        return "recall"
    if any(_element_type(part) in NORMAL_ELEMENT_TYPES for part in segments):
        return None
    if kind == "system" or _string(message.get("direction")).lower() == "system":
        return "gray_tip"
    if any(_element_type(part) == "gray_tip" for part in (message, *segments)):
        return "gray_tip"
    return None


def _clean_pieces(values):
    return list(dict.fromkeys(value.strip() for value in values if isinstance(value, str) and value.strip()))


def _extra_texts(part):
    value = part.get("extraTexts")
    return [value] if isinstance(value, str) else value if isinstance(value, list) else []


def _detail(parts):
    return "；".join(_clean_pieces(value for part in parts for value in (part.get("text"), part.get("summary"), part.get("title"), *_extra_texts(part))))


def _quote_fields(message, metadata, segments, resolve_inner=None):
    replies = [part for part in segments if _element_type(part) == "reply"]
    quotes = [message.get("quote"), message.get("reply"), metadata.get("quote"), metadata.get("reply")]
    quotes.extend(part.get(key) for part in replies for key in ("quote", "reply"))
    fields = [quote for quote in quotes if isinstance(quote, dict)]
    id_fields = ("messageId", "sourceMessageId")
    ref = next((str(value).strip() for part in [*fields, *replies] for field in id_fields
                if type(value := part.get(field)) in (str, int) and str(value).strip()), None)
    if not ref and resolve_inner:
        inner = next((str(value).strip() for part in [*fields, *replies]
                      if type(value := part.get("sourceInnerId")) in (str, int) and str(value).strip()), None)
        if inner:
            ref = resolve_inner(inner)
    summary = _summary([*(part.get(field) for part in [*fields, *replies]
                          for field in ("content", "summary", "quotedText", "text")),
                        *(value for part in replies for value in _extra_texts(part)),
                        *(quote for quote in quotes if isinstance(quote, str))])
    return ref, summary


def _quote_targets_assistant(message, metadata, segments, assistant_accounts: set[str], *, seen_from: str) -> bool:
    replies = [part for part in segments if _element_type(part) == "reply"]
    candidates = [message.get("quote"), message.get("reply"), metadata.get("quote"), metadata.get("reply")]
    for part in replies:
        candidates.append(part)
        candidates.extend(part.get(key) for key in ("quote", "reply"))
    sender_fields = ("senderId", "senderUid", "senderUin", "userId", "uid", "uin")
    for part in candidates:
        if not isinstance(part, dict):
            continue
        for field in sender_fields:
            value = part.get(field)
            if type(value) in (str, int) and str(value).strip() in assistant_accounts:
                return True
        if seen_from == "assistant" and _string(part.get("direction")).lower() in OUTGOING:
            return True
    return False


def _summary(pieces):
    return fit_text("；".join(_clean_pieces(pieces)), INBOUND_MAX_CHARS).rstrip()


def _notice(text):
    # 系统提示用单行，保留完整的提示正文和文件名。
    text = " ".join(line.strip() for line in text.splitlines() if line.strip())
    if text in {"[系统提示]", "[系统提示：]"}:
        return "[系统提示]"
    if text.startswith(SYSTEM_PREFIX) and text.endswith("]"):
        depth = 1
        for index, char in enumerate(text[1:], 1):
            if char == "[":
                depth += 1
            elif char == "]":
                depth -= 1
                if depth == 0:
                    if index == len(text) - 1:
                        return text
                    break
    return f"{SYSTEM_PREFIX}{text}]" if text else "[系统提示]"


def _system_text(message, metadata, segments, system_type, text):
    if system_type == "recall":
        return RECALL_NOTICE if text.strip() in {"", RECALL_NOTICE} else _notice(text)
    gray_tips = [part for part in (message, *segments) if _element_type(part) == "gray_tip"]
    for part in gray_tips:
        name = part.get("name")
        if part.get("mediaSubtype") == 10 and isinstance(name, str) and name.strip():
            outgoing = (_string(metadata.get("rawDirection")) or _string(message.get("direction"))).lower() in OUTGOING
            return _notice(f"{'已接收文件' if outgoing else '对方已接收文件'} {name}")
    detail = text.strip() or "；".join(_clean_pieces(
        value for part in gray_tips for value in (part.get("grayTipText"), *_extra_texts(part))))
    return _notice(detail or _detail(gray_tips))


def _card_text(kind, text, parts):
    data = next((part[kind] for part in parts if isinstance(part.get(kind), dict) and part[kind]), None)
    if kind == "forward":
        if data:
            previews = data.get("previews")
            previews = _clean_pieces(previews) if isinstance(previews, list) else []
            title = _clean_pieces([data.get("title")]) or ["聊天记录"]
            detail = _summary([*title, data.get("summary"), *previews])
        else:
            detail = fit_text(text.strip() or _detail(parts), INBOUND_MAX_CHARS).rstrip()
        return f"[聊天记录：{detail}]" if detail else "[聊天记录]"
    if data:
        headings = _clean_pieces([data.get("title"), data.get("desc")])
        body = _summary([*(headings or [data.get("prompt")]), data.get("url")])
        if body:
            return f"[卡片：{body}]"
    return (text if text.strip() else _detail(parts)) or "[卡片/链接消息]"


def _card_kind(part):
    return next((kind for kind in CARD_TYPES if _object(part.get(kind))), None)


def label_text(value):
    value = _string(value).strip()
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    return value.lstrip("/").strip()


def attachment_name(message):
    metadata = _object(message.get("metadata"))
    parts = [part for part in (*_segments(message, metadata), message) if _element_type(part) in MEDIA_KINDS]
    return clean_filename(_object(metadata.get("app")).get("filename"), *(
        label for part in parts for label in (part.get("name"), label_text(part.get("summary")),
                                             label_text(part.get("faceText")))
        if label not in ("图片", "动画表情", "表情", "语音", "视频")))


def _media_text(kind, part, metadata, text):
    label = MEDIA_LABELS[kind]
    if kind == "file":
        name = clean_filename(part.get("name"), _object(metadata.get("app")).get("filename"))
        return f"[文件：{name}]" if name else "[文件]"
    if kind in ("voice", "video"):
        duration = part.get("duration")
        if type(duration) is int and duration > 0:
            label += f" {duration}秒"
    summary, face = label_text(part.get("summary")), label_text(part.get("faceText"))
    name = label_text(part.get("name"))
    extras = [label_text(value) for value in _extra_texts(part)]
    if kind == "image":
        custom = part.get("mediaSubtype") in (1, 7) or bool(summary and summary != "图片")
        label = "动画表情" if custom else "图片"
        candidates = [summary, face, *extras, label_text(text), name if custom and not summary else ""]
        detail = _summary(value for value in candidates if value not in {"图片", "动画表情"})
    elif kind == "sticker":
        detail = next((value for value in [face, summary, name, *extras, label_text(text)]
                       if value and value not in {"表情", "动画表情", "贴纸"}), "")
        index = part.get("faceIndex")
        if not detail and type(index) in (int, str) and str(index).isdecimal():
            return f"[表情 #{index}]"
    else:
        detail = _summary(value for value in [summary, label_text(text), *extras]
                          if value and value != MEDIA_LABELS[kind])
    return f"[{label}：{detail}]" if detail else f"[{label}]"


def _button_labels(value, depth=0):
    if depth > 6:
        return
    if isinstance(value, list):
        for entry in value:
            yield from _button_labels(entry, depth + 1)
    elif isinstance(value, dict):
        for key in ("label", "visitedLabel", "visited_label", "text"):
            yield value.get(key)
        for key in ("rows", "buttons", "renderData", "render_data", "content"):
            yield from _button_labels(value.get(key), depth + 1)
    elif isinstance(value, str):
        yield value


def _element_text(part, metadata, text):
    kind = _element_type(part)
    if card := _card_kind(part):
        return _card_text(card, text, [part])
    if kind in CARD_TYPES:
        return _card_text(kind, text, [part])
    if kind == "markdown":
        return _string(part.get("markdown")) or text or "[Markdown消息]"
    if kind == "text":
        return text
    if kind in MEDIA_KINDS:
        return _media_text(kind, part, metadata, text)
    if kind == "reply":
        return REPLY_NOTICE
    if kind == "gray_tip":
        return _notice(_string(part.get("grayTipText")) or _detail([part]))
    detail = text if text.strip() else _detail([part])
    if kind == "markdown_button":
        detail = _summary([detail, *(label for field in ("buttons", "button", "keyboard", "markdownButton")
                                      for label in _button_labels(part.get(field)))])
        if not detail:
            return ""
    if kind == "location":
        location = _object(part.get("location")) or _object(part.get("shareLocation"))
        detail = detail or _summary([location.get("name"), location.get("address"), part.get("name"),
                                    part.get("address")])
    if label := DETAIL_LABELS.get(kind):
        return f"[{label}：{detail.strip()}]" if detail else f"[{label}]"
    return detail or "[QQ消息]"


def _render_body(message, metadata, segments, system_type, text, has_quote):
    if system_type:
        return _system_text(message, metadata, segments, system_type, text)
    if not segments:
        return _element_text(message, metadata, text)

    ordered = []
    has_forward = any(_card_kind(part) == "forward" for part in (message, *segments))
    primary_segments = [part for part in segments if _element_type(part) not in {"reply", "gray_tip"}]
    body_segments = [part for part in primary_segments if _element_type(part) != "markdown_button"]
    for part in segments:
        kind = _element_type(part)
        if kind == "reply":
            continue
        part_text = _string(part.get("text"))
        if not part_text and (len(primary_segments) == 1 and kind != "gray_tip"
                              or len(body_segments) == 1 and kind in TEXT_TYPES):
            part_text = text
        if kind != "gray_tip" and kind == _element_type(message) and len(body_segments) == 1:
            part = {**message, **part}
        if kind in TEXT_TYPES:
            ordered.append((True, _element_text(part, metadata, part_text)))
            continue
        if has_forward and (_card_kind(part) or kind) == "ark":
            continue
        summary = _element_text(part, metadata, part_text)
        if summary and summary != "[系统提示]":
            ordered.append((False, summary))

    if has_forward and _card_kind(message) == "forward":
        ordered.append((False, _element_text(message, metadata, text)))
    elif not primary_segments and not ordered:
        if any(_element_type(part) == "reply" for part in segments):
            return text or REPLY_NOTICE
        return _element_text(message, metadata, text)
    if not ordered and _element_type(message) == "markdown":
        fallback = _element_text(message, metadata, text) if text.strip() or not has_quote else ""
        return fallback or (REPLY_NOTICE if has_quote else "")

    has_text = any(is_text for is_text, _ in ordered)
    summaries = [piece for is_text, piece in ordered if not is_text]
    card_texts = {part for summary in summaries if summary.startswith(("[卡片：", "[聊天记录："))
                  for body in [summary.split("：", 1)[1][:-1]] for part in (body, *body.split("；"))}
    # The producer already merges and deduplicates the textual segments. Keep
    # segments for attachments, buttons and older messages without canonical text.
    if (text.strip() and has_text and not has_quote
            and all(_element_type(part) in TEXT_TYPES | {"markdown_button"} for part in primary_segments)):
        return "\n".join([text, *summaries])
    if not has_text and len(primary_segments) == 1 and _element_type(primary_segments[0]) == "file":
        app_name = clean_filename(_object(metadata.get("app")).get("filename"))
        if app_name:
            return f"[文件：{app_name}]"
    lines = []
    previous_text = False
    for is_text, piece in ordered:
        if not piece or (is_text and piece.strip() in card_texts):
            continue
        if previous_text and is_text:
            lines[-1] += piece
        else:
            lines.append(piece)
        previous_text = is_text
    return "\n".join(lines)


def _with_quote(body, quote):
    if quote:
        summary = f"[引用回复：{quote}]"
        return f"{body}\n{summary}" if body and body.strip() not in (quote, REPLY_NOTICE) else summary
    return body


def text_of(message) -> str:
    metadata = _object(message.get("metadata"))
    segments = _segments(message, metadata)
    system_type = _system_type(message, metadata, segments)
    _, quote = (None, "") if system_type else _quote_fields(message, metadata, segments)
    body = _render_body(message, metadata, segments, system_type, _string(message.get("text")), bool(quote))
    return _with_quote(body, quote)


def content_digest(message, text, attachments):
    # Ignore changing directory metadata, local paths, expiring URLs and projection versions.
    parts = _segments(message, _object(message.get("metadata"))) or [message]
    media = [part for part in parts if _element_type(part) in MEDIA_KINDS]
    if isinstance(attachments, list):
        media.extend(part for part in attachments if isinstance(part, dict))
    identities = [{k: part[k] for k in ("id", "kind", "name", "md5", "uuid", "sha256", "size", "fileId",
                                          "faceIndex", "resourceId") if part.get(k) is not None} for part in media]
    return hashlib.sha256(json.dumps([text, identities], sort_keys=True).encode()).hexdigest()


def _mentions_text(text, names) -> bool:
    normalized = re.sub(r"https?://\S+|www\.\S+", "", unicodedata.normalize("NFKC", text).casefold())
    for name in names:
        alias = unicodedata.normalize("NFKC", name.strip()).casefold()
        if len(alias) < 2:
            continue
        token = re.escape(alias)
        if alias.isascii() and any(char.isalnum() for char in alias):
            token = rf"(?<![a-z0-9_.+-]){token}(?![a-z0-9_.+@-])"
        if re.search(token, normalized):
            return True
    return False


def parse_timestamp(value):
    stamp = datetime.fromisoformat(value)
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=timezone.utc)


def to_raw_event(binding, channel, message, *, place_title, sender_name, place_kind,
                 fallback_time=None, recalled=False, source_kind=None, resolve_inner=None) -> RawEvent:
    conversation = str(message["conversationId"])
    sender = str(message.get("senderId") or "")
    outgoing = _string(message.get("direction")).lower() in OUTGOING
    metadata = _object(message.get("metadata"))
    segments = _segments(message, metadata)
    system_type = _system_type(message, metadata, segments)
    raw_text = _string(message.get("text"))
    if (recalled or message.get("recallState") == "recalled") and system_type != "recall":
        # 撤回事件可能附带原消息快照，正文用撤回提示。
        system_type, raw_text = "recall", ""
    is_system = system_type is not None
    if outgoing and not is_system and channel.self_account:
        sender = channel.self_account
    reply_to, quote = (None, "") if is_system else _quote_fields(message, metadata, segments, resolve_inner)
    body = _render_body(message, metadata, segments, system_type, raw_text, bool(quote))
    text = _with_quote(body, quote)
    ids = mentioned_ids(message)
    owner_accounts = set(binding.owner_accounts)
    assistant_accounts = set(binding.assistant_accounts)
    if channel.seen_from == "owner":
        owner_accounts.add(channel.self_account)
    else:
        assistant_accounts.add(channel.self_account)
    mentions = message.get("mentions") if isinstance(message.get("mentions"), dict) else {}
    # bot 类账号的 mentions.self 指 @ 了这个号自己。@所有人（mentions.all）不算点名，
    # 即使上游因此把 self 也标成 true；明确列在 userIds 里的 id 仍然算。
    official_group_at = place_kind == "group" and source_kind in ("GROUP_AT_MESSAGE_CREATE", "AT_MESSAGE_CREATE")
    self_flag = (official_group_at or bool(mentions.get("self"))) and not mentions.get("all")
    texts = (body, raw_text) if not quote and body != raw_text else (body,)
    explicit_owner = bool(ids & owner_accounts) or (self_flag and channel.seen_from == "owner")
    mentions_owner = explicit_owner or any(
        _mentions_text(value, binding.owner_names) for value in texts)
    mentions_assistant = (
        bool(ids & assistant_accounts)
        or (self_flag and channel.seen_from == "assistant")
        or any(_mentions_text(value, binding.assistant_names) for value in texts)
        or (not is_system and _quote_targets_assistant(
            message, metadata, segments, assistant_accounts, seen_from=channel.seen_from))
    )
    from_self = not is_system and (outgoing or sender == channel.self_account)
    occurred = (fallback_time if recalled else None) or message.get("timestamp") or fallback_time
    dedup_key = f"{channel.id}:{message['id']}"
    if system_type == "recall":
        dedup_key += ":recall"
    if is_system:
        sender_info = Sender(account="system", display_name="系统提示")
    else:
        group_card = metadata.get("groupCard") if place_kind == "group" else None
        display = next((value.strip() for value in (group_card, sender_name, metadata.get("senderName"))
                        if isinstance(value, str) and value.strip() and value.strip() != sender), sender or "unknown")
        sender_info = Sender(account=sender or "unknown", display_name=display)
    owner_self = sender in owner_accounts or (from_self and channel.seen_from == "owner")
    from_assistant = not is_system and ((from_self and channel.seen_from == "assistant") or sender in assistant_accounts)
    mentions_owner = not is_system and mentions_owner and not owner_self and not from_assistant
    mentions_assistant = not is_system and mentions_assistant and not from_assistant
    return RawEvent(
        dedup_key=dedup_key,
        occurred_at=parse_timestamp(occurred),
        seen_from=channel.seen_from, from_self=from_self,
        place=Place(id=conversation, kind=place_kind, title=place_title or conversation),
        sender=sender_info,
        metadata={"from_assistant": True} if from_assistant and channel.seen_from == "owner" else {},
        content=[RawContent(type="text", text=text)],
        passive_system=is_system, reply_to=reply_to,
        # 只读阶段：自己发出的话不会@自己，免得把自己的消息当成点名。
        mentions_owner=mentions_owner, mentions_owner_explicit=explicit_owner if mentions_owner else None,
        mentions_assistant=mentions_assistant)
