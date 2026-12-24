"""Load registered files as Gemini Decisions inline content."""
import base64
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import re
import stat

from hypo_agent.shared.media import (
    DEFAULT_PREVIEW_MAX_PIXELS,
    DEFAULT_PREVIEW_MIN_SHORT_EDGE,
    compute_preview_size,
    image_mime,
    preview_size_notice,
)

try:
    from PIL import Image, ImageOps, UnidentifiedImageError
except ImportError:
    Image = None

log = logging.getLogger(__name__)
GEMINI_REQUEST_BYTES = 100_000_000
GEMINI_PDF_BYTES = 50_000_000
GEMINI_MEDIA_COUNT = 6
IMAGE_EDGE = 1568
IMAGE_BYTES = 2_000_000
IMAGE_MAX_PIXELS = DEFAULT_PREVIEW_MAX_PIXELS
IMAGE_MIN_SHORT_EDGE = DEFAULT_PREVIEW_MIN_SHORT_EDGE

_LABELS = {"image": "图片", "audio": "音频", "video": "视频", "document": "PDF"}
_RAW_AUDIO = {"l16": "audio/l16", "alaw": "audio/alaw", "mulaw": "audio/mulaw", "ulaw": "audio/mulaw"}
_ASF_HEADER = bytes.fromhex("3026b2758e66cf11a6d900aa0062ce6c")
_PDF_HEADER = re.compile(rb"%PDF-[12]\.[0-9][\r\n]")


@dataclass(frozen=True)
class AttachmentContext:
    kind: str
    title: str = ""
    file_id: str | None = None
    path: Path | None = None
    root: Path | None = None
    mime: str = ""
    late: bool = False


@dataclass(frozen=True)
class MediaInput:
    attachment: AttachmentContext
    attribution: str
    at: datetime | None = None


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _bmff_mime(header, suffixes, declared):
    box_size = int.from_bytes(header[:4], "big")
    brands = {header[8:12], *(header[i:i+4] for i in range(16, min(box_size, len(header)), 4))}
    if brands & {b"avif", b"avis"}:
        return None
    if brands & {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs"}:
        return "image/heic"
    if brands & {b"mif1", b"msf1"}:
        return "image/heif"
    if any(brand.startswith(b"3gp") for brand in brands) or "3gp" in suffixes:
        return "video/3gpp"
    if b"qt  " in brands:
        return "video/mov"
    if brands & {b"M4A ", b"M4B "} or suffixes & {"m4a", "m4b"} or declared in ("audio/mp4", "audio/m4a", "audio/x-m4a"):
        return "audio/m4a"
    if (brands & {b"isom", b"mp41", b"mp42", b"avc1", b"dash", b"M4V ", b"MSNV"}
            or any(brand.startswith(b"iso") for brand in brands)
            or "mp4" in suffixes or declared == "video/mp4"):
        return "video/mp4"
    return None


def media_mime(header, path, title, declared):
    """Use signatures first and filename/MIME hints to disambiguate shared containers."""
    suffixes = {Path(name).suffix.lower().removeprefix(".") for name in (path, title)}
    declared = declared.partition(";")[0].strip().lower()
    if mime := image_mime(header):
        return mime
    if header.startswith((b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+")):
        return "image/tiff"
    if header.startswith(b"BM"):
        return "image/bmp"
    if _PDF_HEADER.search(header[:1024]):
        return "application/pdf"
    if header[4:8] == b"ftyp":
        return _bmff_mime(header, suffixes, declared)
    if header[4:8] in (b"moov", b"mdat", b"wide", b"free") and ("mov" in suffixes or declared == "video/quicktime"):
        return "video/mov"
    if header.startswith((b"RIFF", b"RIFX", b"RF64")):
        return {b"WAVE": "audio/wav", b"AVI ": "video/avi"}.get(header[8:12])
    if header.startswith(b"FORM") and header[8:12] in (b"AIFF", b"AIFC"):
        return "audio/aiff"
    if header.startswith(b"fLaC"):
        return "audio/flac"
    if header.startswith(b"OggS"):
        if b"OpusHead" in header:
            return "audio/opus" if "opus" in suffixes or declared == "audio/opus" else "audio/ogg"
        if any(marker in header for marker in (b"\x01vorbis", b"\x7fFLAC", b"Speex   ")):
            return "audio/ogg"
        return None
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        if b"\x42\x82\x84webm" not in header:
            return None
        return "audio/webm" if "weba" in suffixes or declared == "audio/webm" else "video/webm"
    if header.startswith(_ASF_HEADER):
        return "video/wmv" if "wmv" in suffixes or declared in ("video/wmv", "video/x-ms-wmv") else None
    if header.startswith(b"FLV\x01") and len(header) >= 9 and header[4] & 1:
        return "video/x-flv"
    if header.startswith((b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3")):
        return "video/mpeg"
    if header.startswith((b"#!SILK_V3", b"\x02#!SILK_V3", b"#!AMR")):
        return None
    if header.startswith(b"ID3") and len(header) >= 10:
        tag_size = sum(byte << shift for byte, shift in zip(header[6:10], (21, 14, 7, 0)))
        frames = header[10 + tag_size + (10 if header[5] & 0x10 else 0):]
        return _mpeg_audio_mime(frames) or ("audio/aac" if "aac" in suffixes else "audio/mpeg")
    if mime := _mpeg_audio_mime(header):
        return mime
    # Raw PCM formats have no container signature.
    if declared in _RAW_AUDIO.values():
        return declared
    return next((_RAW_AUDIO[suffix] for suffix in sorted(suffixes) if suffix in _RAW_AUDIO), None)


def _mpeg_audio_mime(header):
    if header.startswith(b"ADIF") or (len(header) >= 7 and header[0] == 0xff and header[1] & 0xf6 == 0xf0):
        return "audio/aac"
    if (len(header) >= 4 and header[0] == 0xff and header[1] & 0xe0 == 0xe0
            and header[1] & 0x18 != 0x08 and header[1] & 0x06 == 0x02
            and header[2] & 0xf0 != 0xf0 and header[2] & 0x0c != 0x0c):
        return "audio/mpeg"
    return None


@contextmanager
def _open_attachment(att):
    identifier = att.file_id or "未登记"
    if att.path is None or att.root is None:
        log.warning("Gemini Decisions 附件无法读取，本地文件引用缺失（file_id=%s）", identifier)
        yield None
        return
    file = None
    with ExitStack() as stack:
        try:
            path = att.path.resolve()
            if not path.is_relative_to(att.root.resolve()):
                log.warning("Gemini Decisions 附件路径超出文件目录（file_id=%s）", identifier)
            else:
                source = stack.enter_context(open(path, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NONBLOCK)))
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or not info.st_size:
                    log.warning("Gemini Decisions 附件不是非空普通文件（file_id=%s）", identifier)
                elif mime := media_mime(source.read(8192), path, att.title, att.mime):
                    file = source, mime, info.st_size
                else:
                    log.warning("Gemini Decisions 附件格式不受支持或无法识别（file_id=%s，后缀=%s）",
                                identifier, path.suffix)
        except (OSError, RuntimeError) as exc:
            log.warning("Gemini Decisions 附件读取失败（file_id=%s，原因=%s）", identifier,
                        exc.strerror if isinstance(exc, OSError) else type(exc).__name__)
        yield file


def _base64_size(size):
    return 4 * ((size + 2) // 3)


def can_inline_audio(attachments):
    """Check each failed voice part using the same local-file MIME check as the request."""
    if not attachments or len(attachments) > GEMINI_MEDIA_COUNT:
        return False
    total = 0
    for att in attachments:
        with _open_attachment(att) as file:
            if file is None:
                return False
            _, mime, size = file
            if not mime.startswith("audio/"):
                return False
            total += _base64_size(size)
    return total < GEMINI_REQUEST_BYTES


def normalize_image_with_meta(data, mime):
    """Proportionally scale an image without cropping and return ``(bytes, mime, meta)``."""
    if Image is None:
        return data, mime, None
    try:
        source = Image.open(BytesIO(data))
    except UnidentifiedImageError:
        # Gemini accepts HEIF containers even when this Pillow build lacks a decoder.
        if mime in ("image/heic", "image/heif") and 0 < len(data) <= IMAGE_BYTES:
            return data, mime, None
        raise
    with source as image:
        if image.format == "PNG" and image.info.get("default_image"):
            image.seek(1)  # APNG may have a separate poster before its first frame.
        image.load()
        exif_orientation = image.getexif().get(0x0112, 1)
        orig_w, orig_h = (image.height, image.width) if exif_orientation in (5, 6, 7, 8) else image.size
        target_w, target_h, aspect_protected = compute_preview_size(
            orig_w,
            orig_h,
            max_edge=IMAGE_EDGE,
            max_pixels=IMAGE_MAX_PIXELS,
            min_short_edge=IMAGE_MIN_SHORT_EDGE,
        )
        if (image.format in ("JPEG", "PNG", "WEBP") and not getattr(image, "is_animated", False)
                and exif_orientation == 1
                and (target_w, target_h) == image.size
                and len(data) <= IMAGE_BYTES):
            return data, Image.MIME[image.format], {
                "original_width": orig_w,
                "original_height": orig_h,
                "preview_width": orig_w,
                "preview_height": orig_h,
                "scaled": False,
                "aspect_protected": False,
            }
        original_format = image.format
        ImageOps.exif_transpose(image, in_place=True)
        if image.size != (target_w, target_h):
            image = image.resize((target_w, target_h), Image.Resampling.LANCZOS)
        frame = image.convert("RGBA")
        if original_format == "PNG" or (len(data) <= IMAGE_BYTES and original_format != "JPEG"):
            output = BytesIO()
            frame.save(output, "PNG")
            if output.tell() <= IMAGE_BYTES:
                return output.getvalue(), "image/png", {
                    "original_width": orig_w,
                    "original_height": orig_h,
                    "preview_width": frame.width,
                    "preview_height": frame.height,
                    "scaled": frame.size != (orig_w, orig_h),
                    "aspect_protected": aspect_protected,
                }
        rgb = Image.new("RGB", frame.size, "white")
        rgb.paste(frame, mask=frame.getchannel("A"))
        while True:
            for quality in (90, 80, 70, 60):
                output = BytesIO()
                rgb.save(output, "JPEG", quality=quality)
                if output.tell() <= IMAGE_BYTES:
                    return output.getvalue(), "image/jpeg", {
                        "original_width": orig_w,
                        "original_height": orig_h,
                        "preview_width": rgb.width,
                        "preview_height": rgb.height,
                        "scaled": rgb.size != (orig_w, orig_h),
                        "aspect_protected": aspect_protected,
                    }
            if max(rgb.size) == 1:
                raise ValueError("JPEG exceeds image byte budget")
            new_w = max(1, rgb.width * 3 // 4)
            new_h = max(1, rgb.height * 3 // 4)
            if (new_w, new_h) == rgb.size:
                new_w, new_h = max(1, rgb.width - 1), max(1, rgb.height - 1)
            rgb = rgb.resize((new_w, new_h), Image.Resampling.LANCZOS)


def _normalize_image(data, mime):
    encoded, out_mime, _ = normalize_image_with_meta(data, mime)
    return encoded, out_mime


def _load_blocks(item, remaining, *, count_limited):
    att = item.attachment
    identifier = att.file_id or "未登记"
    try:
        with _open_attachment(att) as file:
            if file is None:
                return None
            source, mime, size = file
            kind = "document" if mime == "application/pdf" else mime.partition("/")[0]
            if kind == "document" and size > GEMINI_PDF_BYTES:
                log.warning("Gemini Decisions PDF 超过单文件上限 %d B（file_id=%s）", GEMINI_PDF_BYTES, identifier)
                return None
            if count_limited:
                log.warning("Gemini Decisions 附件超过每批 %d 个的选择上限（file_id=%s）",
                            GEMINI_MEDIA_COUNT, identifier)
                return None
            label = {"type": "text", "text": f"\n[{item.attribution}发送的{_LABELS[kind]}]"}
            block = {"type": kind, "mime_type": mime, "data": ""}
            # Each appended block needs a comma. Base64 adds no JSON escapes.
            cost = len(json_bytes(label)) + len(json_bytes(block)) + 2 + _base64_size(size)
            if cost > remaining:
                log.warning("Gemini Decisions 附件超出请求总上限 %d B 的剩余额度（file_id=%s）",
                            GEMINI_REQUEST_BYTES, identifier)
                return None
            source.seek(0)
            data = source.read(size + 1)
            if len(data) != size:
                log.warning("Gemini Decisions 附件在读取中改变大小（file_id=%s）", identifier)
                return None
    except OSError as exc:
        log.warning("Gemini Decisions 附件读取失败（file_id=%s，原因=%s）", identifier, exc.strerror)
        return None
    if kind == "image":
        try:
            data, block["mime_type"], meta = normalize_image_with_meta(data, mime)
        except Exception as exc:
            # Pillow plugins raise different exceptions for corrupt container/frame data.
            log.warning("Gemini Decisions 跳过无法解码的图片（file_id=%s，原因=%s）", identifier, type(exc).__name__)
            return None
        if meta is not None:
            notice = preview_size_notice(
                meta["original_width"],
                meta["original_height"],
                meta["preview_width"],
                meta["preview_height"],
                aspect_protected=meta["aspect_protected"],
                file_id=att.file_id,
                include_tool_hint=False,
            )
            label = {"type": "text", "text": f"\n[{item.attribution}发送的图片（{notice}）]"}
        cost = len(json_bytes(label)) + len(json_bytes(block)) + 2 + _base64_size(len(data))
        if cost > remaining:
            log.warning("Gemini Decisions 转换后附件超出请求总上限的剩余额度（file_id=%s）", identifier)
            return None
    block["data"] = base64.b64encode(data).decode("ascii")
    return label, block, cost


def inline_content(body, media):
    text = [{"type": "text", "text": body["input"]}]
    remaining = GEMINI_REQUEST_BYTES - len(json_bytes({**body, "input": text}))
    chosen, seen = [], set()
    # Inputs are in display order, with current messages after history.
    for item in reversed(media):
        file_id = item.attachment.file_id
        if file_id and file_id in seen:
            continue
        if file_id:
            seen.add(file_id)
        blocks = _load_blocks(item, remaining, count_limited=len(chosen) >= GEMINI_MEDIA_COUNT)
        if blocks is not None:
            label, block, cost = blocks
            chosen.append((item.at, (label, block)))
            remaining -= cost
    if not chosen:
        return body["input"]
    ordered = sorted(reversed(chosen), key=lambda entry: (entry[0] is not None, entry[0]))
    return [*text, *(block for _, pair in ordered for block in pair)]
