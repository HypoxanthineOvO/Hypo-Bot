"""Shared file index. Catalog permissions are always checked by the caller."""
import hashlib
from io import BytesIO
import logging
from datetime import datetime

from PIL import Image
from pydantic import BaseModel, Field, ValidationError
from typing import Literal

from hypo_agent.schema import AgentError, PackStickerSource, SavedStickerSource
from hypo_agent.shared.media import image_mime

log = logging.getLogger(__name__)


class Reference(BaseModel):
    kind: Literal["saved", "pack"]
    sticker_id: str = Field(min_length=1, max_length=256)
    pack_id: str | None = None
    md5: str | None = Field(default=None, pattern="^[0-9a-f]{32}$")
    sha256: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")
    revision: str | None = None
    verified_at: datetime

    def matches(self, digest, md5):
        return self.sha256 == digest if self.sha256 else bool(md5 and self.md5 == md5)

    def source(self):
        if self.kind == "pack":
            return PackStickerSource(kind="pack", stickerId=self.sticker_id, packId=self.pack_id)
        return SavedStickerSource(kind="saved", stickerId=self.sticker_id)


class CloudIndex(BaseModel):
    assets: dict[str, dict] = Field(default_factory=dict)
    cloud_refs: dict[str, list[Reference]] = Field(default_factory=dict)
    accounts: dict[str, str] = Field(default_factory=dict)

    @classmethod
    def read(cls, catalog):
        try:
            return cls.model_validate_json((catalog.root / "cloud_index.json").read_bytes())
        except FileNotFoundError:
            return cls()
        except (OSError, ValidationError):
            log.warning("微信表情索引无法读取，回退本地文件")
            return cls()

    def write(self, catalog):
        catalog._replace(catalog.root / "cloud_index.json", self.model_dump_json().encode())

    def add_asset(self, content, sticker):
        digest = hashlib.sha256(content).hexdigest()
        alpha = None
        try:
            with Image.open(BytesIO(content)) as image:
                alpha = "A" in image.getbands() or "transparency" in image.info
        except (OSError, ValueError, Image.DecompressionBombError):
            log.warning("无法识别表情透明通道")
        self.assets[digest] = dict(md5=hashlib.md5(content).hexdigest(), mime=image_mime(content[:16]),
            byte_length=len(content), has_alpha=alpha, origin=dict(account=sticker.origin_account,
            message_id=sticker.origin_message_id, asset_id=sticker.origin_asset_id))
        return digest

    def references(self, channel_id):
        return self.cloud_refs.get(self.accounts.get(channel_id), ())

    def lookup(self, channel_id, path, digest, sticker=None):
        refs = self.references(channel_id)
        if not refs:
            return None
        try:
            with path.open("rb") as stream:
                md5 = hashlib.file_digest(stream, "md5").hexdigest()
            for ref in refs:
                if (ref.matches(digest, md5) or sticker and sticker.original_sha256
                        and ref.matches(sticker.original_sha256, sticker.original_md5)):
                    return ref.source()
        except (ValidationError, OSError):
            log.warning("微信表情引用无效，回退本地文件")
        return None


def refresh(catalog, channel, account, refs, *, lightweight=False):
    with catalog.locked():
        index = CloudIndex.read(catalog)
        index.accounts[channel] = account
        # Only carry hashes forward for entries still present in this account's snapshot.
        previous = {(r.kind, r.pack_id, r.sticker_id): r for r in index.cloud_refs.get(account, ())}
        for ref in refs:
            cached = previous.get((ref.kind, ref.pack_id, ref.sticker_id))
            if cached and not ref.sha256 and ref.md5 and cached.md5 in (None, ref.md5):
                ref.sha256 = cached.sha256
        index.cloud_refs[account] = refs
        if lightweight:
            index.write(catalog)
            return None
        hashes = {ref.sha256 for ref in refs if ref.sha256}
        md5s = {ref.md5 for ref in refs if ref.md5 and not ref.sha256}
        hits = 0
        for sticker in catalog.read().stickers:
            if sticker.source.kind != "file":
                continue
            # Counts use catalog fingerprints. Send resolution always rechecks the actual file.
            digest = sticker.sha256
            if not digest or not index.assets.get(digest, {}).get("md5"):
                try:
                    content = catalog.file_path(sticker.source).read_bytes()
                except (OSError, AgentError):
                    log.warning("对账跳过不可读的表情 %s", sticker.id)
                    continue
                if digest and hashlib.sha256(content).hexdigest() != digest:
                    log.warning("对账跳过已变更的表情 %s", sticker.id)
                    continue
                digest = index.add_asset(content, sticker)
            if (digest in hashes or index.assets[digest]["md5"] in md5s
                    or sticker.original_sha256 in hashes or sticker.original_md5 in md5s):
                hits += 1
        index.write(catalog)
        return hits
