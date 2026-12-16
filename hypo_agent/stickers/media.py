"""Normalize file stickers to the limits of agent-wechat's preparation endpoint."""

from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps

MAX_INPUT_BYTES = 25 * 1024 * 1024
MAX_BYTES = 1024 * 1024
MAX_EDGE = 240
MAX_FRAMES = 200
MAX_DURATION_MS = 10_000
MAX_PREP_PIXELS = 16 * 1024 * 1024
MAX_INPUT_PIXELS = 80 * 1024 * 1024
MAX_INPUT_FRAMES = 600
FORMATS = {"GIF": ".gif", "PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}


class StickerMediaError(ValueError):
    pass


def read_media(path: Path) -> bytes:
    with path.open("rb") as handle:
        content = handle.read(MAX_INPUT_BYTES + 1)
    if len(content) > MAX_INPUT_BYTES:
        raise StickerMediaError("source_size_limit")
    return content


def _open(content):
    return Image.open(BytesIO(content), formats=tuple(FORMATS))


def _decode(image):
    pixels = image.width * image.height
    if pixels > MAX_INPUT_PIXELS:
        raise StickerMediaError("image_decode_limit")
    for index in range(MAX_INPUT_FRAMES + 1):
        try:
            image.seek(index)
        except EOFError:
            return
        if index >= MAX_INPUT_FRAMES or pixels * (index + 1) > MAX_INPUT_PIXELS:
            raise StickerMediaError("image_decode_limit")
        image.load()
        yield max(0, int(image.info.get("duration") or 0))


def static_png(content):
    if not content.startswith(b"\x89PNG\r\n\x1a\n"):
        return False
    offset = 8
    while offset + 12 <= len(content):
        chunk = content[offset + 4:offset + 8]
        if chunk == b"acTL":
            return False
        if chunk == b"IEND":
            return True
        offset += 12 + int.from_bytes(content[offset:offset + 4], "big")
    return False


def _size_issues(content, image):
    if len(content) > MAX_BYTES:
        yield "sticker_output_size_limit"
    if image.format == "PNG" and not static_png(content):
        yield "sticker_input_unsupported"
    if max(image.size) > (1024 if image.format == "PNG" else MAX_EDGE):
        yield "sticker_edge_limit"


def _gif_trailer_offset(content):
    def palette_size(flags):
        return (6 << (flags & 7)) if flags & 128 else 0

    if len(content) < 13:
        return None
    offset = 13 + palette_size(content[10])
    while offset < len(content):
        block = content[offset]
        offset += 1
        if block == 0x3b:
            return offset
        if block == 0x21:
            offset += 1  # Extension label.
        elif block == 0x2c and offset + 9 < len(content):
            offset += 10 + palette_size(content[offset + 8])  # Descriptor, palette, LZW code size.
        else:
            return None
        while offset < len(content):
            size = content[offset]
            offset += 1 + size
            if not size:
                break
    return None


def _format_issues(content, image, suffix):
    if image.format == "WEBP":
        yield "webp_requires_normalization"
    elif suffix.lower() not in ({".jpg", ".jpeg"} if image.format == "JPEG" else {FORMATS[image.format]}):
        yield "sticker_extension_mismatch"
    if image.format == "GIF":
        trailer = _gif_trailer_offset(content)
        if trailer is None:
            yield "gif_trailer_missing"
        elif trailer != len(content):
            yield "gif_trailing_data"
    if image.format == "PNG" and not content.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82"):
        yield "png_trailer_missing"
    if image.format == "JPEG" and not content.endswith(b"\xff\xd9"):
        yield "jpeg_trailer_missing"


def media_issues(content: bytes, suffix: str) -> list[str]:
    issues = []
    try:
        with _open(content) as image:
            issues.extend(_size_issues(content, image))
            issues.extend(_format_issues(content, image, suffix))
            durations = list(_decode(image))
            if not durations:
                issues.append("image_no_frames")
            if len(durations) > 1 and image.format != "GIF":
                issues.append("sticker_input_unsupported")
            if len(durations) > MAX_FRAMES or sum(durations) > MAX_DURATION_MS:
                issues.append("sticker_adjustment_required")
            if image.width * image.height * len(durations) > MAX_PREP_PIXELS:
                issues.append("sticker_decoded_size_limit")
        if suffix.lower() == ".png":
            with _open(content) as image:
                image.verify()
    except StickerMediaError as exc:
        issues.append(str(exc))
    except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError):
        issues.append("image_decode_failed")
    return issues


def _png(frame):
    buffer = BytesIO()
    frame.save(buffer, format="PNG")
    return buffer.getvalue()


def _palette(frame, colors):
    transparent = frame.getchannel("A").point(lambda alpha: 255 if alpha < 128 else 0)
    if transparent.getbbox() is None:
        return frame.convert("RGB").quantize(colors)
    indexed = frame.quantize(colors - 1, method=Image.Quantize.FASTOCTREE)
    indexed.paste(255, mask=transparent)
    indexed.info["transparency"] = 255
    return indexed


def _gif(frames, durations, loop):
    # GIF delays have centisecond precision. Keep relative timing when shortening long clips.
    scale = min(1, (MAX_DURATION_MS - MAX_FRAMES * 10) / sum(durations))
    delays = [max(10, int(duration * scale // 10) * 10) for duration in durations]
    for edge, colors, stride in ((240, 256, 1), (192, 128, 1), (160, 96, 2), (120, 64, 4), (96, 48, 8)):
        indexed = []
        timing = []
        for start in range(0, len(frames), stride):
            frame = frames[start].copy()
            frame.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            indexed.append(_palette(frame, colors))
            timing.append(sum(delays[start:start + stride]))
        buffer = BytesIO()
        # A very long stride can leave one frame. Preserve at least the first two.
        if len(indexed) == 1 and len(frames) > 1:
            continue
        options = {"loop": loop} if loop is not None else {}
        indexed[0].save(buffer, format="GIF", save_all=True, append_images=indexed[1:],
                        duration=timing, disposal=2, optimize=False, **options)
        output = buffer.getvalue()
        if not media_issues(output, ".gif"):
            return output
    raise StickerMediaError("sticker_encoder_output_limit")


def normalize(content: bytes, suffix: str) -> tuple[bytes, str]:
    if len(content) > MAX_INPUT_BYTES:
        raise StickerMediaError("source_size_limit")
    # Keep compliant GIFs byte-for-byte to preserve their palettes, timing and hashes.
    issues = media_issues(content, suffix)
    if not issues:
        return content, suffix.lower()
    if "image_decode_limit" in issues:
        raise StickerMediaError("image_decode_limit")
    try:
        with _open(content) as image:
            loop = image.info.get("loop")
            frames, durations = [], []
            for duration in _decode(image):
                if not frames and image.format != "GIF":
                    frame = ImageOps.exif_transpose(image).convert("RGBA")
                else:
                    frame = image.convert("RGBA")
                frame.thumbnail((MAX_EDGE, MAX_EDGE), Image.Resampling.LANCZOS)
                frames.append(frame)
                durations.append(duration)
            if len(frames) == 1:
                return _png(frames[0]), ".png"
            if len(frames) > 1:
                durations = [max(10, duration or 100) for duration in durations]
                if len(frames) > MAX_FRAMES:
                    stride = (len(frames) + MAX_FRAMES - 1) // MAX_FRAMES
                    frames = frames[::stride]
                    durations = [sum(durations[i:i + stride]) for i in range(0, len(durations), stride)]
                return _gif(frames, durations, loop), ".gif"
    except StickerMediaError:
        raise
    except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError) as exc:
        raise StickerMediaError("image_decode_failed") from exc
    raise StickerMediaError("image_no_frames")
