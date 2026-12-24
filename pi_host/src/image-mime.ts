import { constants } from "node:fs";
import { open } from "node:fs/promises";

export function detectImageMimeFromBytes(bytes: Uint8Array): string | null {
  if (bytes.length >= 8 &&
      bytes[0] === 0x89 && bytes[1] === 0x50 && bytes[2] === 0x4e && bytes[3] === 0x47 &&
      bytes[4] === 0x0d && bytes[5] === 0x0a && bytes[6] === 0x1a && bytes[7] === 0x0a) {
    return "image/png";
  }
  if (bytes.length >= 3 && bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff) {
    return "image/jpeg";
  }
  if (bytes.length >= 6) {
    const head6 = Buffer.from(bytes.subarray(0, 6)).toString("latin1");
    if (head6 === "GIF87a" || head6 === "GIF89a") return "image/gif";
  }
  if (bytes.length >= 12) {
    const riff = Buffer.from(bytes.subarray(0, 4)).toString("latin1");
    const webp = Buffer.from(bytes.subarray(8, 12)).toString("latin1");
    if (riff === "RIFF" && webp === "WEBP") return "image/webp";
  }
  return null;
}

export async function detectImageMimeFromFile(path: string): Promise<string | null> {
  const file = await open(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const header = Buffer.alloc(16);
    const result = await file.read(header, 0, header.length, 0);
    return detectImageMimeFromBytes(header.subarray(0, result.bytesRead));
  } finally {
    await file.close();
  }
}

export interface PreviewImageMeta {
  name?: unknown;
  width?: unknown;
  height?: unknown;
  original_width?: unknown;
  original_height?: unknown;
  preview_width?: unknown;
  preview_height?: unknown;
  scaled?: unknown;
  aspect_protected?: unknown;
  original_available?: unknown;
}

function positiveInt(value: unknown): number | null {
  return typeof value === "number" && Number.isInteger(value) && value > 0 ? value : null;
}

export function formatPromptImageLabel(
  fileId: string,
  meta?: PreviewImageMeta,
  fallbackName?: unknown,
): { label: string; isScaledPreview: boolean } {
  const rawName = typeof meta?.name === "string" && meta.name
    ? meta.name
    : (typeof fallbackName === "string" && fallbackName ? fallbackName : undefined);
  const base = rawName ? `${fileId}（${rawName}）` : fileId;
  const origW = positiveInt(meta?.original_width);
  const origH = positiveInt(meta?.original_height);
  const prevW = positiveInt(meta?.preview_width) ?? positiveInt(meta?.width);
  const prevH = positiveInt(meta?.preview_height) ?? positiveInt(meta?.height);
  const isScaledPreview = meta?.scaled === true || (
    origW !== null && origH !== null && prevW !== null && prevH !== null &&
    (origW !== prevW || origH !== prevH)
  );
  if (origW !== null && origH !== null && prevW !== null && prevH !== null) {
    if (isScaledPreview) {
      const kind = meta?.aspect_protected === true ? "长图等比缩放预览" : "等比缩放预览";
      return {
        label: `${base} [${kind} ${prevW}x${prevH}，原始 ${origW}x${origH}；这是等比缩放的轻量预览图，不代表看不到原图细节；如需看清小字或完整细节，请直接调用 archive.read(id="${fileId}", original=true)（不要向对方解释说看不到原图）]`,
        isScaledPreview: true,
      };
    }
    return {
      label: `${base} [${origW}x${origH}]`,
      isScaledPreview: false,
    };
  }
  return { label: base, isScaledPreview: false };
}
