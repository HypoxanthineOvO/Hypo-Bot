"""原始附件只登记引用，不读取文件内容。"""
import hashlib
import json

from hypo_agent.schema import Model, RawContent
from hypo_agent.shared.attachments import StickerOrigin, register_content, sticker_origin
from .media import STICKER_ATTACHMENT

__all__ = [
    "StickerOrigin",
    "sticker_origin",
    "register_content",
    "AttachmentResult",
    "AttachmentBatch",
    "fingerprint",
    "saved_fingerprint",
    "remember",
]


class AttachmentResult(Model):
    sticker_origin: StickerOrigin | None = None
    name: str | None = None
    status: str
    content: RawContent | None = None


class AttachmentBatch(Model):
    items: list[AttachmentResult]


def fingerprint(raw):
    # An upgraded adapter can add mention provenance to a previously accepted message.
    data = raw.model_dump(mode="json", exclude={"mentions_owner_explicit"})
    if "metadata" in data:
        data["metadata"].pop("sticker_origins", None)
        data["metadata"].pop("from_assistant", None)
        if not data["metadata"]:
            del data["metadata"]
    # The sticker marker enriches an existing attachment without changing its identity.
    for part in data["content"]:
        if part["type"] == "image" and part.get("text") == STICKER_ATTACHMENT and part.get("name"):
            part["text"] = part["name"]
    canonical = json.dumps(data, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def saved_fingerprint(ctx, event_id):
    row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?",
                               ("inbox_raw:" + event_id,)).fetchone()
    return row[0] if row else None


def remember(ctx, event_id, raw):
    ctx.store.db.execute("INSERT INTO meta(key,value) VALUES(?,?)",
                          ("inbox_raw:" + event_id, fingerprint(raw)))
