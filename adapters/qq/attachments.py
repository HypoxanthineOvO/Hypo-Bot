"""Fetch the available body and thumbnail variants of a QQ message."""
from adapters.kit.media import MediaStorageError, STATUS_TEXT, clean_filename, content_type, media_name, media_type
from hypo_agent.inbox.attachments import AttachmentBatch, AttachmentResult
from hypo_agent.inbox.media import image_mime
from hypo_agent.schema import AgentError

from .mapping import label_text
from .source import SourceError

_VARIANT_SUFFIXES = frozenset({"normal", "thumb", "thumbnail", "hd"})
_VARIANT_PRIORITY = {"hd": 0, "normal": 1, None: 1, "thumbnail": 2, "thumb": 2}


def source_status(exc):
    if isinstance(exc, AgentError):
        return "forbidden" if exc.error.code == "forbidden" else "failed"
    if isinstance(exc, SourceError):
        if exc.code == "oversized":
            return "oversized"
        if exc.code == "attachment_unavailable":
            return "unavailable"
        if exc.status == 409 or exc.code == "attachment_pending":
            return "pending"
        if exc.status in (401, 403):
            return "forbidden"
        if exc.status == 404:
            return "not_found"
    return "failed"


def asset_name(asset):
    meta = asset.get("metadata") if isinstance(asset.get("metadata"), dict) else {}
    summary = label_text(asset.get("summary") or meta.get("summary")
                         or asset.get("faceText") or meta.get("faceText"))
    if summary in {"图片", "动画表情", "表情", "贴纸", "语音", "视频", "文件"}:
        summary = ""
    return clean_filename(asset.get("name"), asset.get("filename"), summary)


def _group_key(index, asset):
    kind = asset.get("kind")
    variant = asset.get("variant")
    asset_id = asset.get("id")
    base_id = asset_id
    if isinstance(asset_id, str):
        prefix, sep, tail = asset_id.rpartition(":")
        if sep and tail in _VARIANT_SUFFIXES:
            base_id = prefix
    # Video body ('normal') and cover ('thumbnail') are complementary; keep both groups distinct.
    if kind == "video":
        slot = "thumb" if variant in ("thumbnail", "thumb") else "body"
        return ("video", base_id or index, slot)
    return (kind or "unknown", base_id if base_id is not None else index)


async def _try_asset(source, root, channel_id, account, asset, max_bytes, filename, *, defer_transient=False):
    name = asset_name(asset) or filename
    status = asset.get("status") or "pending"
    if status != "available":
        status = {"attachment_pending": "pending", "attachment_unavailable": "unavailable"}.get(
            status, status) if isinstance(status, str) else "failed"
        cdn_on_demand = status == "pending" and any(
            isinstance(asset.get(field), str) and "cdn_on_demand" in asset[field]
            for field in ("reason", "detail")
        )
        if not cdn_on_demand:
            return AttachmentResult(name=name, status=status if status in STATUS_TEXT else "failed")
    size = asset.get("size")
    if type(size) is not int:
        size = asset.get("advertisedSize")
    if type(size) is int and size > max_bytes:
        return AttachmentResult(name=name, status="oversized")
    variant, kind = asset.get("variant"), asset.get("kind")
    name = name or {"image": "图片", "sticker": "表情", "voice": "语音", "video": "视频"}.get(
        kind if isinstance(kind, str) else "", "未命名附件")
    if kind == "video" and variant in ("thumbnail", "thumb"):
        name = "视频封面_" + name

    def describe(head, response_mime):
        mime = image_mime(head) or media_type(response_mime, asset.get("mimeType"))
        return media_name(name, mime), mime, content_type(kind, mime, variant)

    try:
        content = await source.download_attachment(account, asset.get("id"), max_bytes, root=root,
                                                   channel_id=channel_id, describe=describe)
    except MediaStorageError:
        return AttachmentResult(name=name, status="storage_error")
    except (SourceError, AgentError, OSError) as exc:
        status = source_status(exc)
        if defer_transient and status == "failed" and (
            isinstance(exc, OSError)
            or (isinstance(exc, SourceError) and (exc.code == "unreachable" or (exc.status is not None and exc.status >= 500)))
        ):
            status = "pending"
        return AttachmentResult(name=name, status=status)
    return AttachmentResult(name=content.name, status="available", content=content)


async def fetch_attachments(source, root, channel_id, account, message_id, max_bytes, *,
                            filename=None, quiet_stickers=False, skip_asset_ids=None,
                            downloaded_ids=None, raise_list_errors=False, defer_transient=False):
    try:
        assets = await source.list_attachments(account, message_id)
    except (SourceError, AgentError, OSError) as exc:
        if raise_list_errors:
            raise
        return AttachmentBatch(items=[AttachmentResult(name=filename, status=source_status(exc))])

    grouped = {}
    for index, asset in enumerate(assets):
        if (not isinstance(asset, dict) or asset.get("accountId", account) != account
                or asset.get("messageId", message_id) != message_id):
            continue
        grouped.setdefault(_group_key(index, asset), []).append(asset)

    results = []
    for candidates in grouped.values():
        if skip_asset_ids and any(
            str(item.get("id")) in skip_asset_ids for item in candidates if item.get("id") is not None
        ):
            continue
        ordered = sorted(candidates, key=lambda item: _VARIANT_PRIORITY.get(item.get("variant"), 3))
        fallback = None
        chosen = None
        chosen_id = None
        for candidate in ordered:
            outcome = await _try_asset(source, root, channel_id, account, candidate, max_bytes, filename,
                                       defer_transient=defer_transient)
            if outcome.content is not None:
                chosen = outcome
                chosen_id = candidate.get("id")
                break
            if fallback is None or candidate.get("variant") in (None, "normal"):
                fallback = outcome
        if chosen is not None:
            if downloaded_ids is not None and chosen_id is not None:
                downloaded_ids.append(str(chosen_id))
            results.append(chosen)
        elif fallback is not None:
            if quiet_stickers and all(item.get("kind") == "sticker" for item in candidates):
                continue
            results.append(fallback)
    if not results and (quiet_stickers or skip_asset_ids) and grouped:
        return AttachmentBatch(items=[])
    return AttachmentBatch(items=results or [AttachmentResult(name=filename, status="not_found")])
