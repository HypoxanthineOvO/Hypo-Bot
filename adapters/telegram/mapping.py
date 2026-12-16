"""Convert a Telegram message into a Core event."""
from datetime import datetime, timezone
import re

from hypo_agent.schema import Place, RawContent, RawEvent, Sender
from hypo_agent.shared.text_budget import INBOUND_MAX_CHARS, fit_text


DOWNLOAD_LIMIT = 20 * 1024 * 1024
DEFAULT_MIME = {"photo": "image/jpeg", "sticker": "image/webp", "voice": "audio/ogg",
                "video": "video/mp4", "animation": "video/mp4", "video_note": "video/mp4",
                "thumbnail": "image/jpeg"}


def downloadable(item):
    return (isinstance(item, dict) and isinstance(item.get("file_id"), str) and item["file_id"]
            and (type(item.get("file_size")) is not int or item["file_size"] <= DOWNLOAD_LIMIT))


def incoming_media(message):
    photos = message.get("photo")
    if isinstance(photos, list):
        photo = next((photo for photo in reversed(photos) if downloadable(photo)), None)
        if photo:
            yield "photo", photo
    for kind in ("document", "voice", "audio", "sticker", "video", "animation", "video_note"):
        item = message.get(kind)
        if not isinstance(item, dict):
            continue
        if kind == "document" and message.get("animation") is not None:
            continue
        if kind == "sticker" and (item.get("is_animated") or item.get("is_video")):
            continue
        if downloadable(item):
            yield kind, item
        if kind in ("video", "animation", "video_note") and downloadable(thumb := item.get("thumbnail")):
            yield "thumbnail", thumb


def to_raw_event(binding, channel, update, *, topic_names: dict[int, str],
                 bot_username: str = "", bot_id: int | None = None) -> RawEvent | None:
    msg = update.get("message")
    if not isinstance(msg, dict):
        return None
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    user = msg.get("from") or {}
    if type(chat_id) is not int or chat_id not in binding.allowed_chat_ids or user.get("is_bot"):
        return None

    parts = [text] if isinstance(text := msg.get("text") or msg.get("caption"), str) and text.strip() else []
    for field, label in (("photo", "图片"), ("document", "文件"), ("voice", "语音"),
                         ("video", "视频"), ("sticker", "贴纸"), ("audio", "音频"),
                         ("animation", "动图"), ("video_note", "视频留言"), ("location", "位置"),
                         ("venue", "场所"), ("contact", "联系人"), ("poll", "投票")):
        if field == "document" and msg.get("animation") is not None:
            continue  # Telegram also includes a document for animations.
        if (media := msg.get(field)) is not None:
            if field == "document" and isinstance(media, dict) and media.get("file_name"):
                label += "：" + " ".join(str(media["file_name"]).split())
            parts.append(f"[{label}]")
    if (not parts or type(user.get("id")) is not int or type(msg.get("message_id")) is not int
            or type(msg.get("date")) is not int):
        return None

    thread = msg.get("message_thread_id")
    if type(thread) is int and thread > 0:
        place_id = f"{chat_id}:{thread}"
        title = f"Telegram · {topic_names.get(thread, f'话题 {thread}')}"
    else:
        place_id, title = str(chat_id), "Telegram · 主对话"
    reply = msg.get("reply_to_message") or {}
    reply_id = reply.get("message_id")
    reply_to = None
    if type(reply_id) is int and "forum_topic_created" not in reply:
        reply_to = f"{channel.id}:{chat_id}:{reply_id}"
        quote = reply.get("text") or reply.get("caption")
        if isinstance(quote, str) and (quote := " ".join(quote.split())):
            excerpt = fit_text(quote, INBOUND_MAX_CHARS)
            parts.insert(0, f"[引用前文：{excerpt}]")
    reply_sender = reply.get("from") or {}
    reply_username = reply_sender.get("username")
    reply_sender_id = reply_sender.get("id")
    reply_id_matches = type(reply_sender_id) is int and reply_sender_id == bot_id
    reply_name_matches = (bool(bot_username) and isinstance(reply_username, str)
                          and reply_username.casefold() == bot_username.casefold())
    mentioned = bot_username and isinstance(text, str) and re.search(
        rf"(?<![a-z0-9_@])@{re.escape(bot_username)}(?![a-z0-9_])", text, re.IGNORECASE | re.ASCII)
    addressed = chat.get("type") == "private" or bool(mentioned) or (
        reply_to is not None and reply_sender.get("is_bot") is True
        and (reply_id_matches or reply_name_matches))
    display_name = " ".join(str(user[key]) for key in ("first_name", "last_name") if user.get(key))
    return RawEvent(
        dedup_key=f"{channel.id}:{chat_id}:{msg['message_id']}",
        occurred_at=datetime.fromtimestamp(msg["date"], tz=timezone.utc),
        seen_from=channel.seen_from, from_self=False, mentions_assistant=addressed, reply_to=reply_to,
        place=Place(id=place_id, title=title, kind="group" if chat.get("type") in {"group", "supergroup"} else "direct"),
        sender=Sender(account=str(user["id"]), display_name=display_name or user.get("username") or str(user["id"])),
        content=[RawContent(type="text", text="\n".join(parts))])
