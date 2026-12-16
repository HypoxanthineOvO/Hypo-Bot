"""Account-bound WeChat sticker collection operations."""
import asyncio
from datetime import datetime, timezone
import re

from pydantic import BaseModel, ConfigDict, Field
from typing import Literal
from hypo_agent.schema import AgentError
from hypo_agent.stickers.catalog import Catalog
from hypo_agent.stickers.cloud import Reference, refresh
from hypo_agent.stickers.settings import StickerSettings
from .source import SourceError, log, path_id


class CloudRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["reconcile", "save", "move", "remove", "download"]
    key: str = Field(min_length=1)
    sticker_id: str | None = None
    after_id: str | None = None
    pack_id: str | None = None
    asset_id: str | None = None
    path: str | None = None
    origin_account: str | None = None
    origin_message_id: str | None = None
    origin_asset_id: str | None = None


async def wait_job(sender, binding, job):
    deadline = asyncio.get_running_loop().time() + binding.send_poll_timeout_s
    while isinstance(job, dict):
        job = job.get("job", job)
        if not isinstance(job, dict):
            break
        state = str(job.get("state") or job.get("status")).lower()
        if job.get("error") or state in {"failed", "cancelled", "expired", "rejected", "needs_review", "unsupported"}:
            reason, error = job.get("reason"), job.get("error")
            code = reason.get("code") if isinstance(reason, dict) else reason
            if not code:
                code = error.get("code") if isinstance(error, dict) else error
            code = str(code or "sticker_failed")
            log.warning("微信表情任务失败，错误码 %s", code if re.fullmatch(r"[a-zA-Z0-9_.-]+", code) else "sticker_failed")
            raise SourceError(code, "微信表情任务失败",
                              details={"reason": reason, "error": error})
        if state in {"completed", "succeeded", "done", "ready", "available", "success"}:
            return job
        job_id = job.get("jobId") or job.get("id")
        if not job_id or job.get("final"):
            break
        if asyncio.get_running_loop().time() >= deadline:
            raise SourceError("timeout", "微信表情任务尚未完成")
        await asyncio.sleep(binding.send_poll_interval_s)
        job = await sender.sticker_job(binding.account, job_id)
    raise SourceError("invalid_response", "微信表情任务无效")


async def listing(sender, account, resource):
    rows, seen = [], set()
    revision = cursor = None
    while True:
        page = await sender.sticker_request(account, "GET", resource, cursor=cursor)
        if not isinstance(page, dict) or not isinstance(page.get("items"), list):
            raise SourceError("invalid_response", "表情列表无效")
        if revision is not None and revision != page.get("revision"):
            raise SourceError("stale_revision", "表情列表已变化", 409)
        revision = page.get("revision")
        for item in page["items"]:
            if not isinstance(item, dict) or item.get("accountId", account) != account:
                raise SourceError("invalid_response", "表情账号不符")
            rows.append(item)
        cursor = page.get("nextCursor") if page.get("hasMore") is not False else None
        if not cursor and not page.get("hasMore"):
            return rows, revision
        if not cursor or cursor in seen:
            raise SourceError("invalid_response", "表情分页不完整")
        seen.add(cursor)


def reference(item, revision=None, pack=None):
    sticker = item.get("id") or item.get("stickerId")
    if (not sticker or item.get("available") is False or item.get("sendable") is False
            or item.get("status") in {"deleted", "unavailable", "failed", "expired"}):
        return None
    original = item.get("original") or {}
    # v4.8.0 uses the original MD5 as the ID, even when original is null.
    hashes = {}
    if isinstance(sticker, str) and re.fullmatch(r"[0-9a-fA-F]{32}", sticker):
        hashes["md5"] = sticker.lower()
    for key, length in (("md5", 32), ("sha256", 64)):
        if key in hashes:
            continue
        for obj in (original, item):
            value = obj.get(key) if isinstance(obj, dict) else None
            if isinstance(value, str) and re.fullmatch("[0-9a-fA-F]{%d}" % length, value):
                hashes[key] = value.lower()
                break
    if hashes:
        return Reference(kind="pack" if pack else "saved", sticker_id=sticker, pack_id=pack,
                         revision=str(revision) if revision is not None else None,
                         verified_at=datetime.now(timezone.utc), **hashes)


async def reconcile(sender, binding, catalog, quota, saved, revision, *, lightweight=False):
    account = binding.account
    refs = [ref for item in saved if (ref := reference(item, revision))]
    packs, _ = await listing(sender, account, "stickers/packs")
    for pack in packs:
        pack_id = pack.get("id") or pack.get("packId")
        if not pack_id or pack.get("added") is False:
            continue
        items = pack.get("stickers")
        if not isinstance(items, list):
            items, _ = await listing(sender, account, f"stickers/packs/{path_id(pack_id)}/stickers")
        for item in items:
            if (not isinstance(item, dict) or item.get("packId", pack_id) != pack_id
                    or item.get("accountId", account) != account):
                raise SourceError("invalid_response", "专辑表情归属不匹配")
            if ref := reference(item, pack=pack_id):
                refs.append(ref)
    hits = await asyncio.to_thread(refresh, catalog, binding.channel_id, account, refs, lightweight=lightweight)
    return dict(matched=hits, saved_count=len(saved), quota=quota, verified=len(refs))


async def run(adapter, channel_id, request, *, background=False):
    await adapter.ensure_health()
    if not adapter.can_send(channel_id):
        raise AgentError("forbidden", "当前渠道无法管理微信收藏")
    binding, _ = adapter.bindings[channel_id]
    account = binding.account
    sender = adapter.senders[channel_id]
    settings = StickerSettings.load(adapter.config_dir)
    catalog = Catalog(adapter.files_root.parent / settings.catalog_path)
    quota = settings.cloud_saved_quota
    action, key = request.action, request.key
    async with adapter.cloud_locks.setdefault(account, asyncio.Lock()):
        if action == "download":
            fields = {k: v for k, v in (("stickerId", request.sticker_id), ("packId", request.pack_id),
                                        ("assetId", request.asset_id)) if v}
            return await wait_job(sender, binding, await sender.sticker_download(account, key, fields))
        if action == "reconcile" and not background:
            await wait_job(sender, binding, await sender.sticker_sync(account, key, "all"))
        saved, revision = await listing(sender, account, "stickers/saved")
        if action == "save":
            before = {s.get("id") or s.get("stickerId") for s in saved}
            full = dict(saved=False, saved_count=len(saved), quota=quota,
                        message="微信收藏已满，已保留本地表情，未删除任何收藏")
            if len(saved) >= quota:
                return full
            if request.origin_account == account and request.origin_message_id and request.origin_asset_id:
                source = dict(kind="message", messageId=request.origin_message_id, assetId=request.origin_asset_id)
            else:
                source = dict(kind="file", path=str(adapter._resolve_send_file(request.path)))
            try:
                await wait_job(sender, binding, await sender.sticker_saved_add(account, source, key))
            except SourceError as exc:
                if re.search(r"quota|capacity|full|(?:sticker|saved|collection).*limit|已满|容量|上限", f"{exc.code} {exc} {exc.details}", re.I):
                    return full
                raise
        elif action in ("move", "remove"):
            if revision is None or revision == "":
                raise SourceError("invalid_response", "收藏列表缺少版本")
            if action == "move":
                job = await sender.sticker_saved_move(account, request.sticker_id, request.after_id, revision, key)
            else:
                job = await sender.sticker_saved_delete(account, request.sticker_id, revision, key)
            await wait_job(sender, binding, job)
        if action != "reconcile":
            try:
                saved, revision = await listing(sender, account, "stickers/saved")
                result = await reconcile(sender, binding, catalog, quota, saved, revision)
            except (SourceError, AgentError, ValueError) as exc:
                raise AgentError("unavailable", "微信收藏操作已成功，但索引更新失败，请执行 reconcile") from exc
        else:
            result = await reconcile(sender, binding, catalog, quota, saved, revision, lightweight=background)
        if action == "save":
            result["saved"] = True
            added = {s.get("id") or s.get("stickerId") for s in saved} - before
            if len(added) == 1:
                result["saved_id"] = added.pop()
        return result
