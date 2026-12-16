import assert from "node:assert/strict";
import { mkdtemp, readdir, readFile, rm, stat, utimes, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test } from "node:test";
import type { TestContext } from "node:test";
import { formatAcpMcpToolContent, formatCoreToolContent } from "../src/core-tools.ts";

async function mediaDir(t: TestContext): Promise<string> {
  const root = await mkdtemp(join(tmpdir(), "pihost-mcp-media-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  return join(root, "media");
}

function payload(bytes: Buffer, mime_type = "image/png") {
  return { data: bytes.toString("base64"), mime_type };
}

function metadata(block: ReturnType<typeof formatAcpMcpToolContent>[number]) {
  assert.equal(block.type, "text");
  return JSON.parse(block.text);
}

test("native Pi formatting keeps large images inline", () => {
  const image = payload(Buffer.alloc(16_384));
  const [text, attachment] = formatCoreToolContent({ image });
  assert.deepEqual(attachment, { type: "image", data: image.data, mimeType: image.mime_type });
  assert.deepEqual(metadata(text).image, { mime_type: image.mime_type, attached_as_image_block: true });
});

test("ACP keeps images at or below 8192 decoded bytes inline", () => {
  for (const size of [1, 8192]) {
    const image = payload(Buffer.alloc(size));
    const output = { item: { data: { image } }, image };
    const [text, ...attachments] = formatAcpMcpToolContent(output);
    assert.deepEqual(attachments, [{ type: "image", data: image.data, mimeType: image.mime_type }]);
    const attached = { mime_type: image.mime_type, attached_as_image_block: true };
    assert.deepEqual(metadata(text), { item: { data: { image: attached } }, image: attached });
  }
});

test("ACP stages oversized images with private modes and a stable safe path", async t => {
  const dir = await mediaDir(t);
  const bytes = Buffer.alloc(8193, 42);
  const image = payload(bytes, "image/jpeg");
  const output = { item: { id: "../../fixture", data: { width: 128, image } }, image };
  const blocks = formatAcpMcpToolContent(output, dir);
  assert.equal(blocks.length, 1);
  const result = metadata(blocks[0]);
  const staged = result.item.data.image;
  assert.deepEqual(result.image, staged);
  assert.equal(result.item.data.width, 128);
  assert.equal(staged.mime_type, "image/jpeg");
  assert.equal(staged.attached_as_image_block, false);
  assert.equal(staged.image_not_loaded, true);
  assert.equal(dirname(staged.local_path), dir);
  assert.match(staged.local_path.slice(dir.length + 1), /^mcp_[\w-]+_[a-f0-9]{12}\.jpg$/);
  assert.match(staged.next_action, /必须立即调用 read_file 读取 local_path/);
  assert.ok(!("data" in staged));
  assert.deepEqual(await readFile(staged.local_path), bytes);
  assert.equal((await stat(staged.local_path)).mode & 0o777, 0o600);
  assert.equal((await stat(dir)).mode & 0o777, 0o700);
  assert.equal(metadata(formatAcpMcpToolContent(output, dir)[0]).image.local_path, staged.local_path);
  assert.equal((await readdir(dir)).length, 1);
});

test("ACP retains the 40 most recent staged images and preserves unrelated files", async t => {
  const dir = await mediaDir(t);
  const paths: string[] = [];
  for (let i = 0; i < 42; i++) {
    const result = metadata(formatAcpMcpToolContent({ image: payload(Buffer.alloc(8193, i)) }, dir)[0]);
    const path = result.image.local_path;
    await utimes(path, i + 1, i + 1);
    paths.push(path);
    if (i === 0) await writeFile(join(dir, "unrelated.txt"), "keep");
  }
  const retained = (await readdir(dir)).map(name => join(dir, name)).sort();
  assert.deepEqual(retained, [...paths.slice(2), join(dir, "unrelated.txt")].sort());
});

test("ACP reports an unloaded image when staging fails", async t => {
  const dir = await mediaDir(t);
  await writeFile(dir, "not a directory");
  const blocks = formatAcpMcpToolContent({ image: payload(Buffer.alloc(8193)) }, dir);
  assert.equal(blocks.length, 1);
  const { image } = metadata(blocks[0]);
  assert.equal(image.attached_as_image_block, false);
  assert.equal(image.image_not_loaded, true);
  assert.ok(!("local_path" in image) && !("data" in image));
  assert.match(image.next_action, /图片写入本地文件失败/);
});
