import mimetypes
import stat
from pathlib import Path
from hypo_agent.schema import AgentError, Content, FileRef, Label, Model, RawContent, new_id


class StickerOrigin(Model):
    origin_account: str
    origin_message_id: str
    origin_asset_id: str


def sticker_origin(event, ref):
    value = event.metadata.get("sticker_origins", {}).get(ref.path)
    return StickerOrigin.model_validate(value).model_dump() if value else {}


class AttachmentResult(Model):
    sticker_origin: StickerOrigin | None = None
    name: str | None = None
    status: str
    content: RawContent | None = None


class AttachmentBatch(Model):
    items: list[AttachmentResult]


def register_content(ctx, channel_id, event_id, raw_content):
    content = []
    root = (ctx.store.path / "files").resolve()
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
        ref = FileRef(id=new_id("fil"), path=part.path, name=part.name or path.name,
            mime=part.mime or mimetypes.guess_type(path.name)[0] or "application/octet-stream",
            size=size, labels=[Label(info_class="unclassified")], origin=event_id)
        ctx.store.files.put(ref)
        content.append(Content(type=part.type, text=part.text, file_id=ref.id))
    return content
