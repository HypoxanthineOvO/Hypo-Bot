"""Signature detection and proportional preview sizing for media (Layer 0)."""
from __future__ import annotations

import math

DEFAULT_PREVIEW_MAX_EDGE = 1280
DEFAULT_PREVIEW_MAX_PIXELS = 2_400_000
DEFAULT_PREVIEW_MIN_SHORT_EDGE = 640
DEFAULT_PREVIEW_MAX_EXTREME_EDGE = 8192
TALL_ASPECT_RATIO = 3.0


def image_mime(header: bytes) -> str | None:
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return "image/webp"
    return None


def compute_preview_size(
    width: int,
    height: int,
    *,
    max_edge: int = DEFAULT_PREVIEW_MAX_EDGE,
    max_pixels: int = DEFAULT_PREVIEW_MAX_PIXELS,
    min_short_edge: int = DEFAULT_PREVIEW_MIN_SHORT_EDGE,
    max_extreme_edge: int = DEFAULT_PREVIEW_MAX_EXTREME_EDGE,
    tall_ratio: float = TALL_ASPECT_RATIO,
) -> tuple[int, int, bool]:
    """Return ``(preview_width, preview_height, aspect_protected)`` with strict proportional scaling.

    Never crops and never upscales. For ultra-tall/wide images (aspect ratio > ``tall_ratio``),
    scales by pixel budget while keeping the short edge readable (at least ``min_short_edge`` when
    the original supports it), capped at ``max_extreme_edge``.
    """
    if width <= 0 or height <= 0:
        raise ValueError("Image dimensions must be positive")
    long_edge = max(width, height)
    short_edge = min(width, height)
    ratio = long_edge / short_edge
    if ratio > tall_ratio:
        pixel_scale = math.sqrt(max_pixels / (width * height)) if width * height > max_pixels else 1.0
        short_floor_scale = min(1.0, min_short_edge / short_edge)
        scale = min(1.0, max(pixel_scale, short_floor_scale))
        if long_edge * scale > max_extreme_edge:
            scale = max_extreme_edge / long_edge
        new_w = max(1, round(width * scale))
        new_h = max(1, round(height * scale))
        return new_w, new_h, True
    if long_edge <= max_edge:
        return width, height, False
    scale = max_edge / long_edge
    return max(1, round(width * scale)), max(1, round(height * scale)), False


def preview_size_notice(
    original_width: int,
    original_height: int,
    preview_width: int,
    preview_height: int,
    *,
    aspect_protected: bool = False,
    file_id: str | None = None,
    include_tool_hint: bool = True,
    original_fetch_failed: bool = False,
) -> str:
    """Human/LLM-readable label describing proportional preview vs original dimensions."""
    scaled = (preview_width, preview_height) != (original_width, original_height)
    if not scaled:
        if original_fetch_failed:
            return f"原始尺寸 {original_width}x{original_height}；本次原图补拉未成功，当前仅保留现有预览图"
        return f"原始尺寸 {original_width}x{original_height}"
    kind = "长图等比缩放预览" if aspect_protected else "等比缩放预览"
    if original_fetch_failed:
        return (
            f"{kind} {preview_width}x{preview_height}（原始 {original_width}x{original_height}）；"
            "本次原图补拉未成功，当前仅保留等比缩放预览图"
        )
    if include_tool_hint and file_id:
        return (
            f"{kind} {preview_width}x{preview_height}（原始 {original_width}x{original_height}）；"
            "这是等比缩放的轻量预览图，不代表看不到原图细节；"
            f'如需看清小字或完整细节，请直接调用 archive.read(id="{file_id}", original=true)（不要向对方解释说看不到原图）'
        )
    return (
        f"{kind} {preview_width}x{preview_height}（原始 {original_width}x{original_height}）；"
        "这是等比缩放的轻量预览图"
    )
