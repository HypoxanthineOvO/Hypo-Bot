from io import BytesIO

import pytest
from PIL import Image

from hypo_agent.stickers import media


def encode(format_, *, size=(32, 24), frames=1):
    with BytesIO() as stream:
        images = [Image.new("RGBA", size, (40 * index, 20, 100, 255)) for index in range(frames)]
        images[0].save(stream, format=format_, save_all=frames > 1, append_images=images[1:], duration=6000)
        return stream.getvalue()


@pytest.mark.parametrize(("format_", "source_suffix", "frames", "expected_suffix"), [
    ("GIF", ".gif", 2, ".gif"),
    ("WEBP", ".webp", 1, ".png"),
    ("WEBP", ".webp", 2, ".gif"),
    ("PNG", ".apng", 2, ".gif"),
])
def test_normalize_container_and_time_bound(format_, source_suffix, frames, expected_suffix):
    content = encode(format_, size=(300, 250), frames=frames)
    normalized, suffix = media.normalize(content, source_suffix)
    assert suffix == expected_suffix
    assert media.media_issues(normalized, suffix) == []
    with Image.open(BytesIO(normalized)) as image:
        assert max(image.size) <= media.MAX_EDGE
        assert image.n_frames == frames


def test_preserve_clean_gif_and_strip_invalid_trailing_data():
    clean = encode("GIF")
    assert media.normalize(clean, ".gif") == (clean, ".gif")
    contaminated = clean + b"unexpected-tail"
    assert "gif_trailing_data" in media.media_issues(contaminated, ".gif")
    normalized, suffix = media.normalize(contaminated, ".gif")
    assert b"unexpected-tail" not in normalized
    assert media.media_issues(normalized, suffix) == []


def test_bad_container_size_and_frame_limits(monkeypatch):
    with pytest.raises(media.StickerMediaError, match="image_decode_failed"):
        media.normalize(b"GIF89a invalid", ".gif")
    with pytest.raises(media.StickerMediaError, match="source_size_limit"):
        media.normalize(b"x" * (media.MAX_INPUT_BYTES + 1), ".png")
    monkeypatch.setattr(media, "MAX_INPUT_FRAMES", 2)
    with pytest.raises(media.StickerMediaError, match="image_decode_limit"):
        media.normalize(encode("GIF", frames=3), ".gif")


def test_static_png_preserves_hd_and_partial_alpha():
    stream = BytesIO()
    Image.new("RGBA", (1024, 512), (18, 50, 80, 127)).save(stream, format="PNG")
    content = stream.getvalue()
    assert media.normalize(content, ".png") == (content, ".png")
    assert not media.static_png(encode("PNG", frames=2))
    assert media.normalize(encode("PNG", frames=2), ".png")[1] == ".gif"
