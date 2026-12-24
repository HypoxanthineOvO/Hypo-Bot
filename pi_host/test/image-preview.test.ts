import assert from "node:assert/strict";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { detectImageMimeFromBytes, detectImageMimeFromFile, formatPromptImageLabel } from "../src/image-mime.ts";

test("detectImageMimeFromBytes recognizes PNG, JPEG, GIF, and WEBP", () => {
  assert.equal(detectImageMimeFromBytes(Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x00])), "image/png");
  assert.equal(detectImageMimeFromBytes(Buffer.from([0xff, 0xd8, 0xff, 0xe0])), "image/jpeg");
  assert.equal(detectImageMimeFromBytes(Buffer.from("GIF89a\x01\x00")), "image/gif");
  assert.equal(detectImageMimeFromBytes(Buffer.from("RIFF\x00\x00\x00\x00WEBP")), "image/webp");
  assert.equal(detectImageMimeFromBytes(Buffer.from("not an image")), null);
});

test("detectImageMimeFromFile reads magic header safely", async () => {
  const dir = mkdtempSync(join(tmpdir(), "hypo-img-"));
  try {
    const pngPath = join(dir, "sample.bin");
    writeFileSync(pngPath, Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x00, 0x00]));
    assert.equal(await detectImageMimeFromFile(pngPath), "image/png");
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("formatPromptImageLabel annotates scaled proportional previews and tall screenshots", () => {
  const scaled = formatPromptImageLabel("fil_1", {
    name: "screenshot.png",
    original_width: 1080,
    original_height: 8000,
    preview_width: 640,
    preview_height: 4741,
    scaled: true,
    aspect_protected: true,
    original_available: true,
  });
  assert.equal(scaled.isScaledPreview, true);
  assert.match(scaled.label, /长图等比缩放预览 640x4741/);
  assert.match(scaled.label, /原始 1080x8000/);
  assert.match(scaled.label, /轻量预览图/);
  assert.match(scaled.label, /archive\.read\(id="fil_1", original=true\)/);
  assert.match(scaled.label, /不要向对方解释说看不到原图/);

  const unscaled = formatPromptImageLabel("fil_2", {
    name: "icon.png",
    original_width: 128,
    original_height: 128,
    preview_width: 128,
    preview_height: 128,
    scaled: false,
  });
  assert.equal(unscaled.isScaledPreview, false);
  assert.equal(unscaled.label, "fil_2（icon.png） [128x128]");
});
