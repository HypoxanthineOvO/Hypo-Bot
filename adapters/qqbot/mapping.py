"""Translate QQ messages into the Core event contract."""
import json
import mimetypes
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone

from adapters.kit.media import clean_filename, media_type
from hypo_agent.schema import Place, RawContent, RawEvent, Sender

from .config import OPENID

INBOUND_EVENTS = frozenset({"GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE", "C2C_MESSAGE_CREATE"})
LIFECYCLE_EVENTS = frozenset({"GROUP_ADD_ROBOT", "GROUP_DEL_ROBOT"})
MEDIA_TYPES = {"image": 1, "video": 2, "audio": 3, "voice": 3}
MEDIA_SUFFIXES = {
    suffix: kind for kind, suffixes in {
        "image": "png jpg jpeg gif webp bmp",
        "video": "mp4 mov mkv",
        "audio": "silk amr wav mp3 ogg m4a",
    }.items() for suffix in suffixes.split()
}
MEDIA_KIND = {1: "image", 3: "voice"}


@dataclass(frozen=True)
class InboundAttachment:
    name: str
    mime: str | None
    size: int | None
    kind: str
    url: str
    identity: str
    asr: str

    def placeholder(self) -> RawContent:
        size = f"，{self.size} 字节" if self.size is not None else ""
        mime = f"，{self.mime}" if self.mime else ""
        return RawContent(type="text", text=f"[QQ 附件：{self.name}{mime}{size}]")


@dataclass(frozen=True)
class InboundMessage:
    event: RawEvent
    message_id: str
    refidx: str | None
    attachments: list[InboundAttachment]
    reply_idx: str | None
    member_openid: str | None


def identify_media(name: str, mime: str | None, kind: str | None = None) -> int:
    if kind in MEDIA_TYPES:
        return MEDIA_TYPES[kind]
    from_mime = MEDIA_TYPES.get((mime or "").split("/", 1)[0].lower())
    suffix = name.rpartition(".")[2].lower() if "." in name else ""
    return from_mime or MEDIA_TYPES.get(MEDIA_SUFFIXES.get(suffix), 4)


def _string(*values):
    return next((value for value in values if isinstance(value, str) and value.strip()), "")


def _index(value):
    if type(value) in (str, int):
        return str(value).strip() or None
    return None


def _indices(payload):
    scene = payload.get("message_scene")
    ext = scene.get("ext") if isinstance(scene, dict) else None
    fields = {}
    for item in ext if isinstance(ext, list) else ():
        key, _, val = _string(item).partition("=")
        if val.strip():
            fields[key.strip()] = val.strip()
    own = _index(payload.get("msg_idx")) or fields.get("msg_idx")
    reply = _index(payload.get("ref_msg_idx")) or fields.get("ref_msg_idx")
    return own, reply


def _elements(payload, *, quote=False):
    yield payload
    if quote and _index(payload.get("msg_idx")):
        return
    children = payload.get("msg_elements")
    for item in children if isinstance(children, list) else ():
        if isinstance(item, dict):
            yield from _elements(item, quote=quote or payload.get("message_type") == 103)


def _card(ark):
    if isinstance(ark, str):
        try:
            ark = json.loads(ark)
        except (ValueError, RecursionError):
            return "[QQ 卡片]"
    values = []

    def collect(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if key.lower() in {"title", "prompt", "desc", "description", "source", "source_name",
                                  "appname", "app_name", "url", "jumpurl", "jump_url", "qqdocurl", "link"}:
                    if text := _string(child).strip():
                        values.append(text)
                elif key == "value" and _string(value.get("key")).lower().strip("#") in {
                    "title", "prompt", "desc", "source", "link", "url"
                }:
                    values.append(_string(child))
                elif isinstance(child, (dict, list)):
                    collect(child)
        elif isinstance(value, list):
            for item in value:
                collect(item)

    collect(ark)
    return "[QQ 卡片]" + " ".join(dict.fromkeys(values))


def _attachment(item, counts):
    name = clean_filename(item.get("filename"), item.get("name")) or "QQ 附件"
    raw_type = _string(item.get("content_type"), item.get("type")).lower()
    wav = _string(item.get("voice_wav_url"))
    if wav:
        name = name.rsplit(".", 1)[0] + ".wav"
    mime = "audio/wav" if wav else media_type(raw_type, mimetypes.guess_type(name)[0])
    kind = "voice" if wav else MEDIA_KIND.get(identify_media(name, mime, raw_type), "file")
    size = item.get("size")
    key = _string(item.get("id"), item.get("file_uuid")) or f"{kind}:{name}"
    counts[key] += 1
    return InboundAttachment(name, mime, size if type(size) is int and size >= 0 else None,
                             kind, wav or _string(item.get("url")), f"{key}:{counts[key]}",
                             _string(item.get("asr_refer_text")))


def _contents(payload):
    texts, attachments = [], []
    counts = Counter()
    own, reply = _indices(payload)
    for node in _elements(payload):
        if node is not payload:
            idx, ref = _indices(node)
            reply = reply or ref
            if payload.get("message_type") == 103 and idx:
                reply = idx
                # The quoted body is not authored by this sender.
                continue
        if text := _string(node.get("content"), node.get("text")).strip():
            texts.append(text)
        if "ark_data" in node:
            texts.append(_card(node["ark_data"]))
        items = node.get("attachments")
        for item in items if isinstance(items, list) else ():
            if isinstance(item, dict):
                attachment = _attachment(item, counts)
                attachments.append(attachment)
                if attachment.asr:
                    texts.append(attachment.asr)
        kind = node.get("message_type", node.get("type", node.get("element_type")))
        if (not node.get("content") and not node.get("text") and "ark_data" not in node and not items
                and not node.get("msg_elements") and kind is not None):
            texts.append(f"[QQ 消息类型 {kind}]")
    if not texts and not attachments and payload.get("msg_elements"):
        texts.append("[QQ 消息元素]")
    return "\n".join(dict.fromkeys(texts)), attachments, own, reply


def _message_ids(event_type: str, payload: dict):
    if event_type not in INBOUND_EVENTS:
        return None
    author = payload.get("author")
    author = author if isinstance(author, dict) else {}
    group = event_type != "C2C_MESSAGE_CREATE"
    kind = "group" if group else "direct"
    account = _string(
        author.get("member_openid" if group else "user_openid"),
        payload.get("member_openid" if group else "user_openid"),
        author.get("id"),
    )
    place_id = _string(payload.get("group_openid")) if group else account
    message_id = _string(payload.get("id"))
    if message_id and OPENID.fullmatch(account) and OPENID.fullmatch(place_id):
        return kind, account, place_id, message_id
    return None


def to_raw_event(event_type: str, payload: dict, channel, binding, *,
                 received_at: float, bot_id: str = "", group_name: str = "") -> InboundMessage | None:
    ids = _message_ids(event_type, payload)
    if ids is None:
        return None
    kind, account, place_id, message_id = ids
    if not binding.allows(kind, place_id):
        return None

    group = kind == "group"
    author = payload.get("author")
    author = author if isinstance(author, dict) else {}
    bot_ids = binding.bot_member_openids | {value for value in (bot_id, channel.self_account) if value}
    from_self = account in bot_ids or _string(author.get("id")) in bot_ids
    content, attachments, idx, reply = _contents(payload)
    mentions = payload.get("mentions")
    everyone = targeted = False
    for item in mentions if isinstance(mentions, list) else ():
        if isinstance(item, dict):
            if item.get("scope") == "all" or item.get("is_all") is True:
                everyone = True
                continue
            targeted |= item.get("is_you") is True or any(
                _string(item.get(key)) in bot_ids for key in ("id", "member_openid", "user_openid"))
        elif isinstance(item, str):
            targeted |= item in bot_ids
    mentioned = group and (
        targeted or (event_type == "GROUP_AT_MESSAGE_CREATE" and not everyone)
        or any(prefix and content.startswith(prefix) for prefix in binding.group_trigger_prefixes)
        or any(f"<@{bot}>" in content or f"<@!{bot}>" in content for bot in bot_ids)
    )
    if group and everyone and "@全体成员" not in content:
        content = ("@全体成员 " + content).strip()
    display_name = _string(author.get("member_nickname"), payload.get("member_nickname"),
                           author.get("nick"), author.get("nickname"), author.get("username"), account)
    title = _string(payload.get("group_name"), group_name, place_id) if group else display_name
    try:
        timestamp = payload.get("timestamp", "")
        if type(timestamp) in (int, float) or (isinstance(timestamp, str) and timestamp.isdigit()):
            seconds = float(timestamp)
            occurred_at = datetime.fromtimestamp(seconds / 1000 if seconds >= 1e12 else seconds, timezone.utc)
        else:
            occurred_at = datetime.fromisoformat(timestamp)
        if occurred_at.tzinfo is None:
            raise ValueError
    except (TypeError, ValueError, OverflowError, OSError):
        occurred_at = datetime.fromtimestamp(received_at, timezone.utc)
    event = RawEvent(
        dedup_key=f"{channel.id}:{message_id}", occurred_at=occurred_at, seen_from=channel.seen_from,
        from_self=from_self, place=Place(id=place_id, kind=kind, title=title),
        sender=Sender(account=account, display_name=display_name), mentions_assistant=mentioned,
        content=[RawContent(type="text", text=content)] if content else [],
    )
    member = _string(author.get("member_openid"), payload.get("member_openid")) if group else None
    return InboundMessage(event, message_id, idx, attachments, reply, member or None)
