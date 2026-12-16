"""将上游可用的文件放进核心和微信适配器共用的附件目录。"""
import asyncio

from pydantic import Field

from adapters.kit.media import (MEDIA_KINDS, STATUS_TEXT, MediaStorageError, clean_filename, content_type,
                                media_name, media_type, save_media)
from hypo_agent.inbox.attachments import AttachmentBatch, AttachmentResult, StickerOrigin
from hypo_agent.inbox.media import STICKER_ATTACHMENT, image_mime
from .mapping import file_label
from .source import DownloadTooLarge, SourceError

_VARIANT_PRIORITY = {
    "original": 0, "hd": 1, "standard": 2, "normal": 3,
    None: 3, "thumbnail": 4, "thumb": 4,
}
_PRIMARY_VARIANTS = {"original", "hd", "standard", "normal", None}


def _variant_key(asset):
    variant = asset.get("variant") or asset.get("quality")
    return variant.casefold() if isinstance(variant, str) else variant


def _variant_rank(asset):
    return _VARIANT_PRIORITY.get(_variant_key(asset), 5)


class _OversizedAttachment(AttachmentResult):
    message: str = Field(exclude=True)


def result_label(result, filename=None):
    name = filename or result.name
    if result.content:
        return file_label(name)
    if isinstance(result, _OversizedAttachment):
        return file_label(name, result.message)
    return file_label(name, STATUS_TEXT.get(result.status, STATUS_TEXT["failed"]) + "，可按消息编号补查")


def asset_name(asset):
    return clean_filename(asset.get("name"), asset.get("filename"))


def source_status(exc):
    if isinstance(exc, SourceError):
        if exc.status in (401, 403):
            return "forbidden"
        if exc.status == 409:
            status = exc.details.get("status") if isinstance(exc.details, dict) else None
            if isinstance(status, str) and status in {"failed", "pending", "not_found", "unsupported", "forbidden", "oversized"}:
                return status
            return {"attachment_failed": "failed", "attachment_unsupported": "unsupported"}.get(exc.code, "pending")
        if exc.status == 404:
            return "not_found"
        if exc.code == "oversized":
            return "oversized"
    return "failed"


def _retryable_source_error(exc):
    if isinstance(exc, OSError):
        return True
    if exc.status in (401, 403, 404, 413) or exc.code in (
        "forbidden", "not_found", "oversized", "invalid_response", "invalid_id",
    ):
        return False
    return exc.code == "unreachable" or (exc.status == 409 and source_status(exc) == "pending") or (exc.status is not None and exc.status >= 500)


def _group_key(index, asset, message_id):
    kind, variant = asset.get("kind"), _variant_key(asset)
    if kind not in ("image", "sticker", "video"):
        return ("item", index)
    slot = "thumb" if kind == "video" and variant in ("thumbnail", "thumb") else "body"
    asset_id = asset.get("id")
    if isinstance(asset_id, str) and asset_id.startswith("local:") and kind in ("image", "video"):
        return kind, message_id, slot
    media_id = asset.get("mediaId")
    if not isinstance(media_id, str) or not media_id:
        # The native IDs either name the variant alone or suffix the media ID with it.
        media_id = asset_id
        if isinstance(asset_id, str) and isinstance(variant, str):
            if asset_id.casefold() == variant:
                media_id = message_id
            else:
                suffix = asset_id.rsplit(":", 1)[-1].casefold()
                if ":" in asset_id and suffix in _VARIANT_PRIORITY and _VARIANT_PRIORITY[suffix] == _variant_rank(asset):
                    media_id = asset_id.rsplit(":", 1)[0]
    return kind, media_id or message_id, slot


def _group_assets(assets, account, message_id):
    grouped = {}
    for index, asset in enumerate(assets):
        if (not isinstance(asset, dict) or asset.get("kind") not in (None, "unknown", *MEDIA_KINDS)
                or asset.get("accountId", account) != account or asset.get("messageId", message_id) != message_id):
            continue
        asset = dict(asset, messageId=message_id)
        key = _group_key(index, asset, message_id)
        candidates = grouped.setdefault(key, [])
        if any(_variant_key(item) == _variant_key(asset) and item.get("id") != asset.get("id")
               for item in candidates):
            # A second item at the same quality is a separate attachment.
            grouped[("item", index)] = [asset]
        else:
            candidates.append(asset)
    return grouped


async def _try_asset(source, root, channel_id, account, asset, max_bytes, filename, on_demand):
    label = asset_name(asset) or filename
    status = asset.get("status") or "pending"
    fetch_pending = status == "pending" and (on_demand or asset.get("onDemand") is True)
    if status != "available" and not fetch_pending:
        if not isinstance(status, str) or status not in STATUS_TEXT:
            status = "failed"
        return AttachmentResult(name=label, status=status), status == "pending"
    size = asset.get("size")
    if type(size) is not int:
        size = asset.get("advertisedSize")
    kind, variant = asset.get("kind"), _variant_key(asset)

    def describe(head, downloaded_mime):
        mime = image_mime(head) or media_type(asset.get("mimeType"), downloaded_mime) or "application/octet-stream"
        name = label or {"image": "图片", "sticker": "表情", "voice": "语音", "video": "视频"}.get(
            kind if isinstance(kind, str) else "", "未命名附件")
        if kind == "video" and variant in ("thumbnail", "thumb"):
            name = "视频封面_" + name
        if kind in ("image", "sticker", "voice", "video"):
            name = media_name(name, mime)
        return name, mime, content_type(kind, mime, variant)

    try:
        if type(size) is int and size > max_bytes:
            raise DownloadTooLarge(size, max_bytes)
        asset_id = asset.get("id")
        part = await source.save_attachment(account, asset_id, max_bytes, root, channel_id, describe)
    except DownloadTooLarge as exc:
        return _OversizedAttachment(name=label, status="oversized", message=str(exc)), False
    except MediaStorageError:
        return AttachmentResult(name=label, status="storage_error"), False
    except (SourceError, OSError) as exc:
        return AttachmentResult(name=label, status=source_status(exc)), _retryable_source_error(exc)
    name = part.name
    if kind == "sticker" and variant in _PRIMARY_VARIANTS and part.type == "image":
        part.text = STICKER_ATTACHMENT
        return AttachmentResult(name=name, status="available", content=part, sticker_origin=StickerOrigin(
            origin_account=account, origin_message_id=asset["messageId"], origin_asset_id=asset_id)), False
    return AttachmentResult(name=name, status="available", content=part), False


async def _select_asset(source, root, channel_id, account, candidates, max_bytes, filename, completed, has_more_attempts, on_demand):
    fallback = None
    retry_needed = False
    ranked = sorted(candidates, key=_variant_rank)
    for candidate in ranked:
        asset_id = candidate.get("id")
        # An asset ID stays stable across listings, even if its group changes position.
        cacheable = candidate.get("status") == "available" and isinstance(asset_id, str)
        if cacheable and asset_id in completed:
            outcome, retryable = completed[asset_id], False
        else:
            outcome, retryable = await _try_asset(source, root, channel_id, account, candidate, max_bytes, filename, on_demand)
            if cacheable and not retryable:
                completed[asset_id] = outcome
        if outcome.content is not None:
            return outcome, False
        if fallback is None:
            fallback = outcome
        if retryable:
            retry_needed = True
        if has_more_attempts and retryable and _variant_key(candidate) in _PRIMARY_VARIANTS:
            break  # Give this primary variant time before choosing a lower-ranked one.
    if not has_more_attempts and not on_demand:
        # A producer that does not label lazy assets may still make a pending
        # primary available on its content endpoint.
        for candidate in ranked:
            if candidate.get("status") == "pending" and not candidate.get("onDemand"):
                outcome, _ = await _try_asset(source, root, channel_id, account, candidate, max_bytes, filename, True)
                if outcome.content is not None:
                    return outcome, False
                if candidate is ranked[0] and fallback.status == "pending":
                    fallback = outcome
    return fallback, retry_needed


async def transfer_asset(source, account, message_id, quality, asset_id, timeout, interval):
    job = await source.transfer(account, message_id, quality, asset_id)
    deadline = asyncio.get_running_loop().time() + timeout
    while isinstance(job, dict):
        state = str(job.get("state") or job.get("status") or "").lower()
        if state in ("unsupported", "needs_review"):
            raise SourceError(state, "微信媒体任务无法自动完成")
        if state in ("failed", "cancelled", "canceled", "expired", "rejected") or job.get("error"):
            raise SourceError("transfer_failed", "微信媒体任务失败")
        if state in ("completed", "done", "available", "ready", "success", "succeeded") or job.get("final"):
            result = job.get("result") or {}
            return job.get("assetId") or result.get("assetId") or asset_id
        job_id = job.get("jobId") or job.get("id")
        if not job_id:
            break
        if asyncio.get_running_loop().time() >= deadline:
            raise SourceError("transfer_timeout", "微信媒体任务尚未完成")
        await asyncio.sleep(interval)
        job = await source.job(account, job_id)
    raise SourceError("invalid_response", "微信媒体任务无效")


async def fetch_files(source, root, channel_id, account, message_id, max_bytes, *, filename=None, hints=(),
                      retry_delays=(), on_demand=False, available_only=False, defer_transient=False,
                      quality=None, asset_id=None, allow_empty=False):
    if not filename and isinstance(hints, (list, tuple)):
        filename = next((name for item in hints if isinstance(item, dict) and (name := asset_name(item))), None)

    completed = {}
    for attempt in range(len(retry_delays) + 1):
        if attempt:
            await asyncio.sleep(retry_delays[attempt - 1])
        has_more_attempts = attempt < len(retry_delays)
        try:
            assets = await source.list_attachments(account, message_id)
        except (SourceError, OSError) as exc:
            if has_more_attempts and _retryable_source_error(exc):
                continue
            if defer_transient and _retryable_source_error(exc):
                raise SourceError("unreachable", "微信附件列表暂不可用") from exc
            return AttachmentBatch(items=[AttachmentResult(name=filename, status=source_status(exc))])

        if allow_empty and not assets:
            return AttachmentBatch(items=[])
        if asset_id:
            assets = [a for a in assets if isinstance(a, dict) and a.get("id") == asset_id]
        elif quality and quality != "best":
            variants = {"original": ("original", "hd"), "thumbnail": ("thumbnail", "thumb")}
            assets = [a for a in assets if isinstance(a, dict)
                      and _variant_key(a) in variants.get(quality, (quality,))]
        if not assets and quality in ("original", "standard", "thumbnail") and not has_more_attempts:
            try:
                data, mime, actual = await source.image(account, message_id, quality, max_bytes)
                if actual and actual != quality:
                    raise SourceError("quality_unavailable", "微信未返回指定画质")
                mime = image_mime(data[:16]) or mime or "image/jpeg"
                name = media_name(filename or "图片", mime)
                part = await asyncio.to_thread(save_media, root, channel_id, name, mime, data, kind="image",
                                               identity=f"{account}:{message_id}:{quality}")
            except (OSError, RuntimeError, ValueError) as exc:
                raise SourceError("storage_error", "微信图片写入失败") from exc
            return AttachmentBatch(items=[AttachmentResult(name=name, status="available", content=part)])
        if available_only:
            assets = [asset for asset in assets if isinstance(asset, dict) and asset.get("status") == "available"]
        grouped = _group_assets(assets, account, message_id)
        retry_needed = has_more_attempts and not grouped
        results = []
        for candidates in grouped.values():
            outcome, retry_group = await _select_asset(source, root, channel_id, account, candidates, max_bytes,
                                                       filename, completed, has_more_attempts or defer_transient, on_demand)
            results.append(outcome)
            retry_needed |= retry_group
        if defer_transient and not has_more_attempts and (retry_needed or not grouped):
            raise SourceError("unreachable", "微信附件下载暂不可用")
        if not retry_needed or not has_more_attempts:
            return AttachmentBatch(items=results or [AttachmentResult(name=filename, status="not_found")])
