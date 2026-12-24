"""只在适配器边界展开附件，记录本次真正使用的话题。"""
import json
from pathlib import PurePosixPath
from pydantic import ValidationError
from hypo_agent.comms import VERBATIM_SEND_PREFIX
from hypo_agent.schema import AdapterContent, AdapterSend, AgentError, Error, effective_speak_policy
from hypo_agent.shared.text_chunks import text_chunks
from .markdown_plain import render_markdown_plain
from .transport import AdapterFailure


class PayloadFailure(AdapterFailure):
    """申请自身缺资料，换渠道也不能发，整条申请停止。"""


def expand_content(ctx, request, *, render_plain_markdown: bool = False):
    result = []
    root = (ctx.store.path / "files").resolve()
    for part in request.content:
        if part.type != "file":
            data = part.model_dump(exclude={"reply_to", "mentions"})
            if not getattr(part.mentions, "positions", None) and render_plain_markdown and isinstance(data.get("text"), str):
                data["text"] = render_markdown_plain(data["text"])
            result.append(AdapterContent(**data))
            continue
        ref = ctx.store.files.get(part.file_id)
        if ref is None:
            raise PayloadFailure(Error(code="not_found", message="待发送的附件登记不存在，整条消息未发送"))
        relative = PurePosixPath(ref.path)
        if (not ref.path or relative.is_absolute() or ".." in relative.parts
                or "\\" in ref.path or not (root / ref.path).resolve().is_relative_to(root)):
            raise PayloadFailure(Error(code="invalid_request", message="附件路径不在文件目录内，整条消息未发送"))
        if not ref.name or not ref.mime:
            raise PayloadFailure(Error(code="invalid_request", message="附件信息不完整，整条消息未发送"))
        try:
            result.append(AdapterContent(**part.model_dump(exclude={"reply_to", "mentions", "file_id"}),
                file_id=ref.id, path=ref.path, name=ref.name, mime=ref.mime, size=ref.size))
        except ValidationError as exc:
            raise PayloadFailure(Error(code="invalid_request", message="附件信息不正确，整条消息未发送")) from exc
    return result


def original_topic(ctx, request, route):
    row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?",
                               ("outbound_topic:" + request.id,)).fetchone()
    try:
        saved = json.loads(row[0]) if row else None
    except ValueError as exc:
        raise PayloadFailure(Error(code="unavailable", message="原发送话题损坏，不能安全重发")) from exc
    if isinstance(saved, dict) and saved.get("place_key") == route and "topic" in saved:
        return saved["topic"]
    target = ctx.gate.effective_owner_target(request)
    if row or (target and target.topic):
        raise PayloadFailure(Error(code="unavailable", message="缺少原发送话题，不能安全重发"))
    return None


def prepare(ctx, request, route, caps, *, replay=False):
    place = ctx.store.places.get(route)
    if effective_speak_policy(place) == "silent":
        raise PayloadFailure(Error(code="forbidden", message="场所未允许助手发言，整条消息未发送"))
    if replay:
        topic = original_topic(ctx, request, route)
        if topic is not None and not caps.supports_topics:
            raise PayloadFailure(Error(code="unavailable", message="原发送话题已不受支持，未改投默认位置"))
    else:
        resolved = ctx.gate.resolve_topic(request, route)
        topic = resolved if caps.supports_topics else None
    verbatim = request.from_node == "core" and request.id.startswith(VERBATIM_SEND_PREFIX)
    content = expand_content(ctx, request,
        render_plain_markdown=bool(getattr(caps, "render_markdown_plain", False)) and not verbatim)
    # Telegram and QQ advertise the legacy 10000 budget and split rendered text
    # themselves. Lower limits apply to individual plain-text parts.
    if 0 < caps.max_text_len < 10000:
        parts = []
        for part in content:
            if part.type == "text" and len(part.text or "") > caps.max_text_len:
                parts.extend(part.model_copy(update={"text": chunk})
                             for chunk in text_chunks(part.text, caps.max_text_len))
            else:
                parts.append(part)
        content = parts
    source_parts = [part for part in request.content if part.type == "sticker"]
    try:
        if source_parts:
            resolved = iter(ctx.stickers.prepare(request, route, caps, source_parts, automatic=False))
            content = [next(resolved) if part.type == "sticker" else part
                       for part in content]
        elif replay and ctx.gate.meta_get(f"sticker:payload:{request.id}:{route}"):
            # Only pre-upgrade mixed payloads need the original order on idempotent replay.
            legacy = ctx.gate.meta_get(f"sticker:selection:{request.id}") or {}
            if legacy.get("id") and legacy.get("route") == route:
                parts = ctx.stickers.selected_parts(legacy)
                images = ctx.stickers.prepare(request, route, caps, parts, automatic=True)
                split = int(legacy.get("before", False))
                content = images[:split] + content + images[split:]
    except AgentError as exc:
        raise PayloadFailure(exc.error) from exc
    target = ctx.gate.effective_owner_target(request)
    important = target is not None and target.owner_tier == "important"
    text = next((part for part in request.content if part.type == "text" and (part.text or "").strip()), None)
    body = AdapterSend(as_group=request.as_group, snd_id=request.id, place_id=route.split(":", 1)[1], content=content, topic=topic,
                       reply_to=text.reply_to if text else None, mentions=text.mentions if text else None,
                       disable_notification=False if important else None)
    with ctx.store.transaction():
        ctx.store.set_send_route(request.id, route)
        ctx.store.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
            ("outbound_topic:" + request.id, json.dumps({"place_key": route, "topic": topic})))
    return body
