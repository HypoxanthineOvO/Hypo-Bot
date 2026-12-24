"""Unit tests for proportional non-cropping preview scaling and tall-screenshot protection."""
from __future__ import annotations

from io import BytesIO
from PIL import Image

from hypo_agent.judge import media
from hypo_agent.schema import FileRef
from hypo_agent.shared.media import compute_preview_size, preview_size_notice
from hypo_agent.tools.file_preview import image_preview


def test_compute_preview_size_preserves_aspect_and_protects_tall_screenshots():
    # Regular image scales to max_edge proportionally
    w, h, protected = compute_preview_size(2000, 1000, max_edge=1280)
    assert (w, h, protected) == (1280, 640, False)

    # Small image is never upscaled
    assert compute_preview_size(400, 300, max_edge=1280) == (400, 300, False)

    # Tall phone screenshot (1080x8000): short edge stays readable (>= 640px) and ratio stays exact
    tw, th, t_protected = compute_preview_size(1080, 8000, max_edge=1280)
    assert t_protected is True
    assert tw >= 640
    orig_ratio = 1080 / 8000
    prev_ratio = tw / th
    assert abs(orig_ratio - prev_ratio) / orig_ratio < 0.01


def test_judge_normalize_image_with_meta_tall_screenshot():
    img = Image.new("RGB", (1080, 8000), (240, 240, 240))
    buf = BytesIO()
    img.save(buf, "PNG")
    encoded, out_mime, meta = media.normalize_image_with_meta(buf.getvalue(), "image/png")
    assert out_mime in ("image/png", "image/jpeg")
    assert meta is not None
    assert meta["original_width"] == 1080 and meta["original_height"] == 8000
    assert meta["scaled"] is True and meta["aspect_protected"] is True
    assert meta["preview_width"] >= 640
    with Image.open(BytesIO(encoded)) as result:
        assert result.size == (meta["preview_width"], meta["preview_height"])
    notice = preview_size_notice(
        meta["original_width"], meta["original_height"],
        meta["preview_width"], meta["preview_height"],
        aspect_protected=meta["aspect_protected"],
        file_id="fil_tall",
    )
    assert "轻量预览图" in notice and "1080x8000" in notice
    assert 'archive.read(id="fil_tall", original=true)' in notice
    assert "不要向对方解释说看不到原图" in notice


def test_file_preview_returns_proportional_preview_and_metadata(tmp_path):
    img = Image.new("RGB", (2400, 1200), (30, 90, 180))
    buf = BytesIO()
    img.save(buf, "PNG")
    raw = buf.getvalue()
    p = tmp_path / "big.png"
    p.write_bytes(raw)
    ref = FileRef(id="fil_big", path="big.png", name="big.png", mime="image/png", size=len(raw), origin="evt_1")
    with p.open("rb") as handle:
        text, truncated, status, extra = image_preview(handle, ref, "image/png")
    assert status == "ok" and not truncated
    assert extra["original_width"] == 2400 and extra["original_height"] == 1200
    assert extra["preview_width"] == 1280 and extra["preview_height"] == 640
    assert extra["scaled"] is True and extra["original_available"] is True
    assert "等比缩放" in text and "2400x1200" in text and "1280x640" in text and "轻量预览图" in text
    assert 'archive.read(id="fil_big", original=true)' in text
    assert "不要向对方解释说看不到原图" in text


def test_preview_size_notice_tool_hint_and_fetch_failed_and_judge_label(tmp_path):
    no_hint = preview_size_notice(
        2400, 1200, 1280, 640, file_id="fil_1", include_tool_hint=False
    )
    assert "1280x640" in no_hint and "2400x1200" in no_hint and "轻量预览图" in no_hint
    assert "archive.read" not in no_hint
    assert "不要向对方解释" not in no_hint

    no_id = preview_size_notice(2400, 1200, 1280, 640, file_id=None, include_tool_hint=True)
    assert "archive.read" not in no_id and "id=..." not in no_id

    failed = preview_size_notice(
        2400, 1200, 1280, 640, file_id="fil_1", original_fetch_failed=True
    )
    assert "本次原图补拉未成功" in failed and "archive.read" not in failed

    img = Image.new("RGB", (2400, 1200), (10, 20, 30))
    buf = BytesIO()
    img.save(buf, "PNG")
    p = tmp_path / "judge.png"
    p.write_bytes(buf.getvalue())
    att = media.AttachmentContext(kind="image", title="judge.png", file_id="fil_j", path=p, root=tmp_path, mime="image/png")
    item = media.MediaInput(attachment=att, attribution="群友")
    loaded = media._load_blocks(item, 50_000_000, count_limited=False)
    assert loaded is not None
    label_block, _img_block, _cost = loaded
    assert "轻量预览图" in label_block["text"] and "2400x1200" in label_block["text"]
    assert "archive.read" not in label_block["text"]
