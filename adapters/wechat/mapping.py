"""把 Hypo-WeChat 的 message.created 事件转成核心的原始事件。

两类数据源字段略有不同（已对照真实服务核对）：
- local-reader（本人大号）：direction 为 in/out，mentions 为 {"users": [wxid…]}。
- agent-wechat（助手小号）：direction 为 incoming/outgoing，
  mentions 为 {"all", "self", "userIds": [wxid…], …}。
会话 id 私聊是对方 wxid，群是 <数字>@chatroom，与 seed 里 place_key 的写法一致。
"""
from datetime import datetime
import re
from adapters.kit.media import clean_filename
from hypo_agent.schema import Place, RawContent, RawEvent, Sender
from hypo_agent.shared.text_budget import INBOUND_MAX_CHARS, fit_text

OUTGOING = {"out", "outgoing", "send", "sent"}
PLACEHOLDER = {"image": "[图片]", "voice": "[语音]", "video": "[视频]", "file": "[文件]",
               "sticker": "[表情]", "location": "[位置]", "recall": "[撤回了一条消息]",
               "unsupported": "[暂不支持的消息]", "unknown": "[未知类型消息]"}


def mentioned_ids(message) -> set[str]:
    mentions = message.get("mentions") or {}
    if not isinstance(mentions, dict):
        return set()
    ids = []
    for key in ("users", "userIds"):
        value = mentions.get(key)
        if isinstance(value, list):
            ids.extend(str(item.get("id") if isinstance(item, dict) else item) for item in value)
    return {i for i in ids if i}


def file_name(message):
    metadata = message.get("metadata") or {}
    app = metadata.get("app") or {}
    media = (message.get("media"), metadata.get("media"))
    return clean_filename(app.get("filename"), app.get("title"), *(
        item.get(key) for items in media if isinstance(items, list)
        for item in items if isinstance(item, dict) for key in ("name", "filename")))


def file_label(name, status=None):
    return f"[文件{'：' + name if name else ''}{'（' + status + '）' if status else ''}]"


SUMMARY_NAMES = {
    "contact_card": "名片", "call": "通话", "note": "笔记", "mini_program": "小程序",
    "channels_live": "视频号直播", "transfer": "转账", "red_packet": "红包", "split_bill": "群收款",
    "location_sharing": "位置共享", "file_upload": "文件上传", "group_announcement": "群公告",
}


def rich_fields(message):
    metadata = message.get("metadata") or {}
    fields = {key: value for key in ("link", "summary", "mediaGroup")
              if (value := message.get(key) or metadata.get(key)) is not None}
    if "link" not in fields and (message.get("kind") == "link" or message.get("appMessageType") in (5, "5")):
        app = metadata.get("app") or {}
        fields["link"] = {k: app[k] for k in ("title", "url", "description", "thumbnailUrl") if app.get(k)}
    return fields


def rich_text(message, text):
    fields = rich_fields(message)
    lines = []
    for key, data in fields.items():
        if not isinstance(data, dict):
            continue
        kind = data.get("kind") or data.get("type") or message.get("kind")
        title = {"link": "链接", "mediaGroup": "媒体组"}.get(key, SUMMARY_NAMES.get(kind, "摘要"))
        if key == "link":
            fields_to_render = (data.get(k) for k in ("title", "description", "url"))
        else:
            fields_to_render = (v for k, v in data.items() if k not in ("kind", "type"))
        values = [str(v) for v in fields_to_render
                  if isinstance(v, (str, int, float)) and str(v) and str(v) not in text]
        if values or key != "link":
            lines.append(f"[{title}] " + " · ".join(values))
    if not lines:
        return text
    if text in (PLACEHOLDER["unknown"], PLACEHOLDER["unsupported"], "[链接]"):
        text = ""
    return fit_text("\n".join(filter(None, [text, *lines])), INBOUND_MAX_CHARS)


def text_of(message) -> str:
    kind = message.get("kind") or "unknown"
    text = message.get("text")
    app = (message.get("metadata") or {}).get("app") or {}
    if kind == "link":
        details = list(dict.fromkeys(value.strip() for value in (app.get("title"), app.get("url"))
                                     if isinstance(value, str) and value.strip()))
        return "\n".join(details) or text or "[链接]"
    if kind == "text" and message.get("quote") and text and text.lstrip().startswith("<"):
        return app.get("title") or text
    if kind in {"text", "system"} and text:
        return text
    if kind == "file":
        return file_label(file_name(message))
    return text or PLACEHOLDER.get(kind, PLACEHOLDER["unknown"])


def quote_of(message):
    quote = message.get("quote")
    if not isinstance(quote, dict):
        return None, fit_text(quote.strip(), INBOUND_MAX_CHARS) if isinstance(quote, str) else ""
    ref = next((str(value).strip() for key in ("messageId", "id", "serverId", "svrid", "sourceMessageId", "localId")
                if type(value := quote.get(key)) in (str, int) and str(value).strip()), None)
    summary = next((fit_text(" ".join(value.split()), INBOUND_MAX_CHARS)
                    for key in ("embeddedText", "text", "content", "summary", "body", "title")
                    if isinstance(value := quote.get(key), str) and value.strip()), "")
    if summary:
        sender = next((value.strip() for key in ("senderName", "author", "displayName", "displayname", "nickname")
                       if isinstance(value := quote.get(key), str) and value.strip()), "")
        if sender and not summary.startswith((f"{sender}：", f"{sender}:")):
            summary = f"{sender}：{summary}"
    return ref, summary


def quote_sender_id(message) -> str | None:
    quote = message.get("quote")
    if not isinstance(quote, dict):
        return None
    for key in ("senderId", "chatusr", "fromusr", "fromUser", "authorId", "userId"):
        value = quote.get(key)
        if isinstance(value, str):
            candidate = value.strip()
            if candidate and not candidate.endswith("@chatroom"):
                return candidate
    return None


def quote_targets_assistant(message, assistant_accounts: set[str], *, seen_from: str) -> bool:
    quote = message.get("quote")
    if not isinstance(quote, dict):
        return False
    quoted_sender = quote_sender_id(message)
    if quoted_sender and quoted_sender in assistant_accounts:
        return True
    if seen_from == "assistant" and (quote.get("direction") or "").lower() in OUTGOING:
        return True
    return False


def is_recall(message, recalled=False):
    return recalled or message.get("kind") == "recall" or message.get("recallState") == "recalled"


def message_key(channel_id, message, recalled=False):
    return f"{channel_id}:{message['id']}" + (":recall" if is_recall(message, recalled) else "")


MIN_NAME_LENGTH = 2


def _mentions_text(text, names) -> bool:
    # 少于 2 个字的称呼（如“贺”）太容易误中，忽略。
    return any(len(name.strip()) >= MIN_NAME_LENGTH and name.strip() in text for name in names)


def to_raw_event(binding, channel, message, *, place_title, sender_name, fallback_time=None, recalled=False,
                 file_text=None) -> RawEvent:
    conversation = str(message["conversationId"])
    sender = str(message.get("senderId") or "")
    outgoing = (message.get("direction") or "").lower() in OUTGOING
    if not sender and outgoing:
        sender = channel.self_account
    recall = is_recall(message, recalled)
    passive = recall or message.get("kind") == "system"
    text = PLACEHOLDER["recall"] if recall else file_text or text_of(message)
    if not recall:
        text = rich_text(message, text)
    reply_to, quote = (None, "") if passive else quote_of(message)
    ids = mentioned_ids(message)
    owner_accounts = set(binding.owner_accounts)
    assistant_accounts = set(binding.assistant_accounts)
    if channel.seen_from == "owner":
        owner_accounts.add(channel.self_account)
    else:
        assistant_accounts.add(channel.self_account)
    mentions = message.get("mentions") if isinstance(message.get("mentions"), dict) else {}
    # agent-wechat 的 mentions.self 指 @ 了这个号自己。@所有人（mentions.all）不算点名，
    # 即使上游因此把 self 也标成 true；明确列在 userIds 里的 wxid 仍然算。
    self_flag = bool(mentions.get("self")) and not mentions.get("all")
    explicit_owner = bool(ids & owner_accounts) or (self_flag and channel.seen_from == "owner")
    mentions_assistant = (
        bool(ids & assistant_accounts)
        or (self_flag and channel.seen_from == "assistant")
        or _mentions_text(text, binding.assistant_names)
        or (not passive and quote_targets_assistant(message, assistant_accounts, seen_from=channel.seen_from))
    )
    from_self = not passive and (outgoing or sender == channel.self_account)
    from_assistant = not passive and ((from_self and channel.seen_from == "assistant") or sender in assistant_accounts)
    mentions_owner = (not passive and not (from_self and channel.seen_from == "owner")
                      and (explicit_owner or _mentions_text(text, binding.owner_names)))
    occurred = (fallback_time if recalled else None) or message.get("timestamp") or fallback_time
    return RawEvent(
        dedup_key=message_key(channel.id, message, recalled),
        occurred_at=datetime.fromisoformat(occurred),
        seen_from=channel.seen_from, from_self=from_self,
        place=Place(id=conversation, kind="group" if conversation.endswith("@chatroom") else "direct",
                    title=place_title or conversation),
        sender=Sender(account=sender or "unknown", display_name=sender_name or sender or "unknown"),
        content=[RawContent(type="text", text=f"{text}\n[引用：{quote}]" if quote else text)],
        metadata={} if recall else rich_fields(message), passive_system=passive, reply_to=reply_to,
        # 只读阶段：自己发出的话不会@自己，免得把自己的消息当成点名。
        mentions_owner=mentions_owner, mentions_owner_explicit=explicit_owner if mentions_owner else None,
        mentions_assistant=not passive and mentions_assistant and not from_assistant)
