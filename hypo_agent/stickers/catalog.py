"""Local YAML sticker catalog and content-addressed group captures."""

from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator
import yaml

from hypo_agent.shared.media import image_mime
from hypo_agent.schema import AgentError, Model, PackStickerSource, SavedStickerSource, StickerId, Time
from .media import StickerMediaError, normalize, read_media, static_png
from .cloud import CloudIndex

MEDIA_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".mov", ".mp4"}
IMAGE_SUFFIX = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}


class FileSource(Model):
    kind: Literal["file"] = "file"
    path: str = Field(min_length=1)

    @field_validator("path")
    @classmethod
    def relative_path(cls, value):
        path = Path(value)
        if path.is_absolute() or ".." in path.parts or "\\" in value or path.suffix.lower() not in MEDIA_SUFFIXES:
            raise ValueError("表情文件须位于目录下，使用图片、GIF、MOV 或 MP4")
        return value


class Sticker(Model):
    id: StickerId
    source: Annotated[SavedStickerSource | PackStickerSource | FileSource, Field(discriminator="kind")]
    literal: str = Field(default="", max_length=500)
    usage_note: str = Field(default="", max_length=1000)
    tags: list[str] = Field(default_factory=list)
    pack_title: str | None = None
    scopes: list[str] = Field(min_length=1)
    origin_place: str | None = None
    creator: Literal["saved", "pack", "stolen", "self_made"]
    needs_owner_note: bool = False
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    collected_at: Time | None = Field(default=None, exclude_if=lambda value: value is None)
    md5: str | None = Field(default=None, pattern="^[0-9a-f]{32}$")
    original_sha256: str | None = Field(default=None, pattern="^[0-9a-f]{64}$", exclude_if=lambda v: v is None)
    original_md5: str | None = Field(default=None, pattern="^[0-9a-f]{32}$", exclude_if=lambda v: v is None)
    origin_account: str | None = None
    origin_message_id: str | None = None
    origin_asset_id: str | None = None
    origin_file_id: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("scopes")
    @classmethod
    def clean_scopes(cls, values):
        scopes = list(dict.fromkeys(value.strip() for value in values))
        if not all(scopes):
            raise ValueError("表情作用域不能为空")
        return scopes

    @model_validator(mode="after")
    def validate_capture(self):
        if self.creator == "stolen" and (not self.origin_place or not self.sha256 or self.source.kind != "file"):
            raise ValueError("收集的表情须保留来源群、内容哈希及文件路径")
        if self.creator == "self_made" and (
            self.source.kind != "file" or Path(self.source.path).parts[0] != "custom"
        ):
            raise ValueError("自制表情须登记 custom/ 中的文件")
        return self

    def description(self):
        return "\n".join(value for value in (
            f"用法：{self.usage_note.strip()}" if self.usage_note.strip() else "",
            f"画面：{self.literal.strip()}" if self.literal.strip() else "",
            f"标签：{' '.join(self.tags)}" if self.tags else "",
            f"专辑：{self.pack_title}" if self.pack_title else "",
        ) if value)


class CatalogData(Model):
    stickers: list[Sticker] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_ids(self):
        if len({sticker.id for sticker in self.stickers}) != len(self.stickers):
            raise ValueError("表情目录的 id 不能重复")
        return self


class Catalog:
    def __init__(self, path):
        self.path = Path(path)
        self.root = self.path.parent

    def read(self):
        try:
            return CatalogData.model_validate(yaml.safe_load(self.path.read_text(encoding="utf-8")) or {})
        except FileNotFoundError:
            return CatalogData()
        except (OSError, yaml.YAMLError, ValueError) as exc:
            raise AgentError("unavailable", "表情目录无法读取或格式有误") from exc

    @contextmanager
    def locked(self):
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            with self.path.with_suffix(".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                yield
        except OSError as exc:
            raise AgentError("unavailable", "表情目录无法保存") from exc

    @contextmanager
    def edit(self):
        with self.locked():
            current = self.read()
            before = current.model_dump(mode="json")
            yield current.stickers
            after = current.model_dump(mode="json")
            if after != before:
                self._replace(self.path, yaml.safe_dump(after, allow_unicode=True, sort_keys=False).encode())

    @staticmethod
    def _replace(path, content):
        with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
            staged = Path(temp.name)
            try:
                temp.write(content)
                temp.flush()
                os.fsync(temp.fileno())
                temp.close()
                staged.replace(path)
            finally:
                staged.unlink(missing_ok=True)

    def file_path(self, source):
        path = (self.root / source.path).resolve()
        if not path.is_relative_to(self.root.resolve()):
            raise AgentError("forbidden", "表情文件须位于目录内")
        if not path.is_file():
            raise AgentError("not_found", "表情文件不存在")
        return path

    def checked_file(self, sticker):
        path = self.file_path(sticker.source)
        if sticker.creator == "self_made":
            digest = self.custom_file_digest(path)
        else:
            try:
                with path.open("rb") as handle:
                    digest = hashlib.file_digest(handle, "sha256").hexdigest()
            except OSError as exc:
                raise AgentError("not_found", "表情文件无法读取") from exc
        if sticker.sha256 and digest != sticker.sha256:
            raise AgentError("invalid_request", "表情文件已改变，须重新登记")
        return path, digest

    def capture(self, path, place, *, collected_at=None, origin_file_id=None,
                origin_account=None, origin_message_id=None, origin_asset_id=None):
        try:
            content = read_media(path)
            suffix = IMAGE_SUFFIX.get(image_mime(content[:16]))
            if not suffix:
                return
            original = content
            content, suffix = normalize(content, suffix)
        except StickerMediaError as exc:
            raise AgentError("invalid_request", f"收集的表情无法规范化（{exc}）") from exc
        except OSError as exc:
            raise AgentError("unavailable", "收集的表情文件无法读取") from exc
        digest = hashlib.sha256(content).hexdigest()
        with self.edit() as stickers:
            if any(self.digest(sticker) == digest for sticker in stickers):
                return
            filename = f"collected/{digest}{suffix}"
            destination = self.root / filename
            destination.parent.mkdir(exist_ok=True)
            if not destination.parent.resolve().is_relative_to(self.root.resolve()):
                raise AgentError("forbidden", "收集的表情须位于目录内")
            self._replace(destination, content)
            sticker = Sticker(id=f"stolen-{digest}", source=FileSource(path=filename),
                literal="聊天中收集的表情包",
                usage_note=f"在 {place} 收集的表情包，适合在当前群/会话轻松聊天、接梗或活跃气氛时顺手使用。",
                scopes=[place], origin_place=place, creator="stolen", needs_owner_note=False, sha256=digest,
                collected_at=collected_at, origin_file_id=origin_file_id, md5=hashlib.md5(content).hexdigest(),
                origin_account=origin_account, origin_message_id=origin_message_id, origin_asset_id=origin_asset_id)
            if original != content:
                sticker.original_sha256 = hashlib.sha256(original).hexdigest()
                sticker.original_md5 = hashlib.md5(original).hexdigest()
            stickers.append(sticker)
            index = CloudIndex.read(self)
            index.add_asset(original, sticker)
            if original != content:
                index.add_asset(content, sticker)
            index.write(self)
            return True

    def digest(self, sticker):
        if sticker.sha256:
            return sticker.sha256
        if sticker.source.kind == "file":
            try:
                with self.file_path(sticker.source).open("rb") as handle:
                    return hashlib.file_digest(handle, "sha256").hexdigest()
            except (AgentError, OSError):
                return None

    def pending(self):
        return [sticker for sticker in reversed(self.read().stickers)
                if sticker.creator == "stolen" and sticker.needs_owner_note]

    def custom_digest(self, source):
        return self.custom_file_digest(self.file_path(source))

    def custom_file_digest(self, path):
        if not path.is_relative_to((self.root / "custom").resolve()):
            raise AgentError("forbidden", "自制表情须位于 custom/ 下")
        try:
            with path.open("rb") as handle:
                content = handle.read(1024 * 1024 + 1)
        except OSError as exc:
            raise AgentError("not_found", "自制表情文件无法读取") from exc
        mime = image_mime(content[:16])
        if mime == "image/png" and content[12:16] == b"IHDR" and len(content) >= 24:
            if not static_png(content):
                raise AgentError("invalid_request", "自制 PNG 须为静态图")
            width = int.from_bytes(content[16:20], "big")
            height = int.from_bytes(content[20:24], "big")
        elif mime == "image/gif" and len(content) >= 13:
            width = int.from_bytes(content[6:8], "little")
            height = int.from_bytes(content[8:10], "little")
        else:
            raise AgentError("invalid_request", "自制表情请使用 PNG 或 GIF")
        edge = 1024 if mime == "image/png" else 240
        if not (0 < width <= edge and 0 < height <= edge and len(content) <= 1024 * 1024):
            raise AgentError("invalid_request", f"自制表情须为 {edge}×{edge} 像素以内且不超过 1 MiB")
        return hashlib.sha256(content).hexdigest()

    def register_custom(self, sticker):
        sticker.sha256 = self.custom_digest(sticker.source)
        with self.edit() as stickers:
            if existing := next((item for item in stickers if item.id == sticker.id), None):
                if existing == sticker:
                    return existing
                raise AgentError("duplicate", "表情编号已登记")
            if any(self.digest(item) == sticker.sha256 for item in stickers):
                raise AgentError("duplicate", "同一表情文件已登记")
            index = CloudIndex.read(self)
            index.add_asset(self.file_path(sticker.source).read_bytes(), sticker)
            index.write(self)
            stickers.append(sticker)
            return sticker

    def update(self, sticker_id, usage_note=None, scopes=None, *, tags=None, pack_title=None):
        with self.edit() as stickers:
            for index, sticker in enumerate(stickers):
                if sticker.id == sticker_id:
                    fields = {"usage_note": usage_note, "scopes": scopes, "tags": tags, "pack_title": pack_title}
                    update = {key: value for key, value in fields.items() if value is not None}
                    if usage_note is not None:
                        update["needs_owner_note"] = not bool(usage_note.strip()) if sticker.creator == "stolen" else False
                    stickers[index] = Sticker.model_validate({**sticker.model_dump(), **update})
                    return stickers[index]
            raise AgentError("not_found", "表情编号不在目录中")
