"""Shared attachment registration and sticker provenance helpers (Layer 0)."""
from __future__ import annotations

import mimetypes
from pathlib import Path
import stat

from hypo_agent.schema import AgentError, Content, FileRef, Label, Model, new_id


class StickerOrigin(Model):
    origin_account: str
    origin_message_id: str
    origin_asset_id: str


def sticker_origin(event, ref) -> dict:
    value = event.metadata.get("sticker_origins", {}).get(ref.path)
    return StickerOrigin.model_validate(value).model_dump() if value else {}


def register_content(ctx, channel_id, event_id, raw_content, *, file_meta: dict | None = None):
    content = []
    root = (ctx.store.path / "files").resolve()
    event_meta = {}
    events_repo = getattr(ctx.store, "events", None)
    if events_repo is not None:
        event = events_repo.get(event_id)
        if event is not None:
            event_meta = event.metadata.get("channel_v1") or {}
    asset_paths = event_meta.get("asset_paths") or {}
    asset_dims = event_meta.get("asset_dimensions") or {}
    for part in raw_content:
        if part.type == "text":
            if part.path:
                raise AgentError("invalid_request", "文字内容不能携带附件路径")
            content.append(Content(type="text", text=part.text))
            continue
        if not part.path or not Path(part.path).parts:
            raise AgentError("invalid_request", "附件缺少相对路径")
        path = (root / part.path).resolve()
        if not path.is_relative_to(root / channel_id) or Path(part.path).parts[0] != channel_id:
            raise AgentError("forbidden", "附件只能来自本渠道的文件目录")
        try:
            info = path.stat()
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise AgentError("not_found", "附件文件不存在") from exc
        if not stat.S_ISREG(info.st_mode):
            raise AgentError("not_found", "附件文件不存在")
        size = info.st_size
        if part.size is not None and part.size != size:
            raise AgentError("invalid_request", "附件大小与登记信息不一致")
        extra_meta = {}
        mapped_asset_id = (file_meta or {}).get("asset_id") or asset_paths.get(part.path)
        if mapped_asset_id:
            extra_meta["asset_id"] = mapped_asset_id
            dims = asset_dims.get(mapped_asset_id) or {}
            if dims.get("original_width") and dims.get("original_height"):
                extra_meta["original_width"] = int(dims["original_width"])
                extra_meta["original_height"] = int(dims["original_height"])
            if "preview_only" in dims:
                extra_meta["preview_only"] = bool(dims["preview_only"])
        if file_meta:
            for k in ("original_width", "original_height", "preview_only"):
                if k in file_meta and file_meta[k] is not None:
                    extra_meta[k] = file_meta[k]
        ref = FileRef(
            id=new_id("fil"),
            path=part.path,
            name=part.name or path.name,
            mime=part.mime or mimetypes.guess_type(path.name)[0] or "application/octet-stream",
            size=size,
            labels=[Label(info_class="unclassified")],
            origin=event_id,
            **extra_meta,
        )
        ctx.store.files.put(ref)
        content.append(Content(type=part.type, text=part.text, file_id=ref.id))
    return content
