"""能力附件归档到自己的子目录，FileRef.path 统一相对 data/files/。"""
import base64
from pathlib import Path
import shutil
from hypo_agent.schema import AgentError, FileRef, new_id


def register_files(ctx, call, result):
    result = dict(result)
    registered = []
    root = (ctx.store.path / "files").resolve()
    for item in result.get("files", []):
        if not isinstance(item, dict):
            raise AgentError("unavailable", "能力附件格式不正确")
        file_id = new_id("fil")
        name = item.get("name", "附件")
        if not isinstance(name, str) or not name:
            raise AgentError("unavailable", "能力附件缺少文件名")
        directory = (root / "capability" / call.capability_id).resolve()
        if directory == root / "capability" or not directory.is_relative_to(root / "capability"):
            raise AgentError("forbidden", "能力附件只能保存在自己的子目录")
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / file_id
        if "text" in item or "content_base64" in item:
            content = (item["text"].encode("utf-8") if "text" in item else
                       base64.b64decode(item["content_base64"], validate=True))
            path.write_bytes(content)
        else:
            relative = Path(item.get("path", ""))
            if (relative.is_absolute() or ".." in relative.parts or not relative.parts
                    or relative.parts[0] == "files"):
                raise AgentError("forbidden", "能力附件路径必须相对核心附件区")
            source = (root / relative).resolve()
            if not source.is_relative_to(root) or not source.is_file():
                raise AgentError("forbidden", "能力附件只能引用核心附件区中的文件")
            shutil.copyfile(source, path)
        ref = FileRef(id=file_id, path=path.relative_to(root).as_posix(),
            name=name, mime=item.get("mime", "text/plain" if "text" in item else "application/octet-stream"),
            size=path.stat().st_size, labels=call.labels, origin=call.id)
        ctx.store.files.put(ref)
        registered.append(ref.model_dump(mode="json"))
    if "files" in result:
        result["files"] = registered
    return result
