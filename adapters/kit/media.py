"""Shared limits and storage for attachments received by adapters."""
import asyncio
import hashlib
import mimetypes
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

from hypo_agent.schema import RawContent

MEDIA_KINDS = frozenset({"file", "image", "sticker", "voice", "video"})
IMAGE_EXTENSIONS = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}

STATUS_TEXT = {
    "pending": "附件暂未就绪", "metadata_only": "上游仅有附件元数据",
    "failed": "附件获取失败", "unsupported": "上游暂不支持读取附件",
    "unavailable": "附件暂不可用", "oversized": "附件超过下载大小上限",
    "not_found": "上游未返回附件记录", "forbidden": "上游未授予附件读取权限",
    "storage_error": "附件无法保存到核心目录",
}


def clean_filename(*values):
    for value in values:
        if isinstance(value, str):
            name = re.sub(r"[\x00-\x1f\x7f]", "", value.replace("\\", "/").rsplit("/", 1)[-1]).strip()
            if name and name not in {".", ".."}:
                return name
    return None


def media_type(*values):
    for value in values:
        if isinstance(value, str):
            mime = value.partition(";")[0].strip().lower()
            if "/" in mime and mime != "application/octet-stream":
                return mime
    return None


def media_name(name, mime):
    path = Path(name)
    guessed = mimetypes.guess_type(name)[0]
    if mime and guessed != mime:
        if path.suffix and mime in ("application/zip", "application/x-zip-compressed", "text/plain"):
            return name  # Generic container and text types often accompany a more specific name.
        suffix = IMAGE_EXTENSIONS.get(mime) or mimetypes.guess_extension(mime)
        if suffix:
            return str(path.with_suffix(suffix))
    return name


def content_type(kind, mime, variant=None):
    if (mime or "").startswith("image/") or variant == "thumbnail":
        return "image"
    if kind == "voice" or (mime or "").startswith("audio/"):
        return "voice"
    return "file"


class StagedMedia:
    def __init__(self, root, channel_id, identity=None):
        self.root = root
        self.channel_id = channel_id
        self.digest = hashlib.sha256()
        if identity is not None:
            self.digest.update(identity.encode() + b"\0")
        self.file = None
        self.head = b""
        self.size = 0

    def open(self):
        root = self.root.resolve()
        directory = root / self.channel_id
        if directory.parent != root or directory.resolve() != directory:
            raise OSError("Invalid channel attachment directory")
        root.mkdir(parents=True, exist_ok=True)
        self.directory = directory
        self.file = NamedTemporaryFile(dir=directory if directory.is_dir() else root, delete=False)

    def write(self, chunk):
        if len(self.head) < 16:
            self.head += chunk[:16 - len(self.head)]
        self.file.write(chunk)
        self.digest.update(chunk)
        self.size += len(chunk)

    def finish(self, name, mime, kind):
        suffix = Path(name).suffix[:16].lower()
        filename = self.digest.hexdigest() + (suffix if re.fullmatch(r"\.[a-z0-9]+", suffix) else "")
        path = Path(self.file.name)
        self.file.close()
        if self.directory.resolve() != self.directory:
            raise OSError("Invalid channel attachment directory")
        self.directory.mkdir(exist_ok=True)
        path.replace(self.directory / filename)
        return RawContent(type=kind, path=f"{self.channel_id}/{filename}", name=name, text=name,
                          mime=mime, size=self.size)

    def close(self):
        if self.file is not None:
            try:
                self.file.close()
            finally:
                Path(self.file.name).unlink(missing_ok=True)


def save_media(root, channel_id, name, mime, content, *, kind="file", identity=None):
    stage = StagedMedia(root, channel_id, identity)
    try:
        stage.open()
        stage.write(content)
        return stage.finish(name, mime, kind)
    finally:
        stage.close()


class DownloadTooLarge(ValueError):
    def __init__(self, size=None, *, streaming=False):
        super().__init__()
        self.size = size
        self.streaming = streaming


class MediaStorageError(OSError):
    pass


async def thread_io(fn, *args):
    """Let an in-flight operation finish before its caller can close the file."""
    work = asyncio.create_task(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        await asyncio.gather(work, return_exceptions=True)
        raise


def _check_download(response, max_bytes):
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise ValueError("Attachment response must use identity encoding")
    length = response.headers.get("content-length", "")
    if length.isascii() and length.isdecimal():
        digits = length.lstrip("0") or "0"
        if len(digits) > len(str(max_bytes)) or int(digits) > max_bytes:
            raise DownloadTooLarge(digits)


async def _bounded_chunks(response, max_bytes):
    remaining = max_bytes
    async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
        remaining -= len(chunk)
        if remaining < 0:
            raise DownloadTooLarge(max_bytes - remaining, streaming=True)
        yield chunk


async def bounded_content(response, max_bytes, *, mutable=False):
    _check_download(response, max_bytes)
    if mutable:
        content = bytearray()
        async for chunk in _bounded_chunks(response, max_bytes):
            content.extend(chunk)
        return content
    return b"".join([chunk async for chunk in _bounded_chunks(response, max_bytes)])


async def save_response_media(response, max_bytes, root, channel_id, describe, *, identity=None):
    _check_download(response, max_bytes)
    stage = StagedMedia(root, channel_id, identity)

    async def store(fn, *args):
        try:
            return await thread_io(fn, *args)
        except (OSError, ValueError, RuntimeError) as exc:
            raise MediaStorageError("Unable to save attachment") from exc

    try:
        await store(stage.open)
        async for chunk in _bounded_chunks(response, max_bytes):
            await store(stage.write, chunk)
        name, mime, kind = describe(stage.head, response.headers.get("content-type"))
        return await store(stage.finish, name, mime, kind)
    finally:
        await store(stage.close)
