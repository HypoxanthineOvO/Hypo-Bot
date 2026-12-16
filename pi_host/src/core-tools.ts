import { createHash, randomUUID } from "node:crypto";
import { mkdtempSync, readdirSync, renameSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { Type } from "@sinclair/typebox";
import type { TSchema } from "@sinclair/typebox";
import type { ToolDefinition } from "@earendil-works/pi-coding-agent";
import { privateDirectory } from "./files.ts";

export const MANAGER_TOOLS = [
  "archive.search", "archive.read", "archive.write", "capability.list", "capability.call",
  "outbox.send", "commentary.say", "ask.owner", "task.open", "task.update", "task.close", "route.handoff",
  "worker.spawn", "worker.inject", "context.messages", "context.notices", "task.list",
  "issue.create", "issue.update", "issue.close", "issue.list",
] as const;
export const TOOLS_BY_KIND = {
  director: [...MANAGER_TOOLS, "node.propose", "people.propose", "ask.answer", "grant.standing", "owner.delegation"],
  manager: MANAGER_TOOLS,
  chat: ["archive.search", "archive.read", "outbox.send", "route.handoff", "context.messages"],
} as const;
export type NodeKind = keyof typeof TOOLS_BY_KIND;

const READ_ONLY_NAMES = [
  "archive.search", "archive.read", "context.messages", "context.notices", "task.list", "capability.list", "issue.list",
];
export const READ_ONLY_TOOLS = new Set([...READ_ONLY_NAMES, ...READ_ONLY_NAMES.map(modelName)]);

export function hasShortCoreToolDeadline(name: string): boolean {
  return READ_ONLY_TOOLS.has(name) || name.startsWith("memory.");
}

export interface CoreTool {
  name: string;
  description: string;
  parameters: Record<string, unknown>;
}

export function modelName(name: string): string {
  return name.replace(".", "__");
}

type CoreToolContent = { type: "text"; text: string } | { type: "image"; data: string; mimeType: string };
type ImagePayload = { data: string; mime_type: string };
const IMAGE_EXTENSIONS: Record<string, string> = {
  "image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp",
};
const IMAGE_MIME_TYPES = new Set(Object.keys(IMAGE_EXTENSIONS));

function record(value: unknown): Record<string, unknown> | undefined {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : undefined;
}

function imagePayload(value: unknown): ImagePayload | undefined {
  const image = record(value);
  if (typeof image?.data === "string" && image.data.length > 0 &&
      typeof image.mime_type === "string" && IMAGE_MIME_TYPES.has(image.mime_type)) {
    return { data: image.data, mime_type: image.mime_type };
  }
}

export function formatCoreToolContent(output: unknown): CoreToolContent[] {
  const outer = record(output);
  const item = record(outer?.item);
  const data = record(item?.data);
  const nested = imagePayload(data?.image);
  const top = imagePayload(outer?.image);
  const image = nested ?? top;
  if (!image) return [{ type: "text", text: JSON.stringify(output) }];

  const attachment = (mime_type: string) => ({ mime_type, attached_as_image_block: true });
  const sanitized = { ...outer };
  if (nested) sanitized.item = { ...item, data: { ...data, image: attachment(nested.mime_type) } };
  if (top) sanitized.image = attachment(top.mime_type);
  return [
    { type: "text", text: JSON.stringify(sanitized) },
    { type: "image", data: image.data, mimeType: image.mime_type },
  ];
}

export const MCP_INLINE_IMAGE_MAX_BYTES = 8192;
const MCP_MEDIA_MAX_FILES = 40;
const STAGED_IMAGE_NAME = /^mcp_[\w-]{1,64}_[a-f0-9]{12}\.(png|jpg|gif|webp)$/;
let temporaryMediaDir: string | undefined;

function pruneStagedImages(dir: string, current: string): void {
  try {
    const older = readdirSync(dir, { withFileTypes: true })
      .filter(entry => entry.isFile() && entry.name !== current && STAGED_IMAGE_NAME.test(entry.name))
      .map(entry => {
        const path = join(dir, entry.name);
        return { path, mtime: statSync(path, { throwIfNoEntry: false })?.mtimeMs ?? 0 };
      })
      .sort((a, b) => b.mtime - a.mtime);
    for (const { path } of older.slice(MCP_MEDIA_MAX_FILES - 1)) rmSync(path, { force: true });
  } catch {
    // Pruning is best-effort and must not prevent the current image from being read.
  }
}

function stageMcpImage(bytes: Buffer, mimeType: string, fileId: unknown, mediaDir?: string): string {
  const dir = mediaDir ? resolve(mediaDir) : (temporaryMediaDir ??= mkdtempSync(join(tmpdir(), "hypo-bridge-media-")));
  privateDirectory(dir);
  const safeId = typeof fileId === "string" ? fileId.replace(/[^\w-]/g, "_").slice(0, 64) : "";
  const digest = createHash("sha256").update(bytes).digest("hex").slice(0, 12);
  const name = `mcp_${safeId || "img"}_${digest}.${IMAGE_EXTENSIONS[mimeType]}`;
  const path = join(dir, name);
  const pending = `${path}.${randomUUID()}.tmp`;
  try {
    writeFileSync(pending, bytes, { flag: "wx", mode: 0o600 });
    renameSync(pending, path);
  } catch (error) {
    try { rmSync(pending, { force: true }); } catch { /* Best-effort cleanup. */ }
    throw error;
  }
  pruneStagedImages(dir, name);
  return path;
}

export function formatAcpMcpToolContent(output: unknown, mediaDir?: string): CoreToolContent[] {
  const outer = record(output);
  const item = record(outer?.item);
  const data = record(item?.data);
  const nested = imagePayload(data?.image);
  const top = imagePayload(outer?.image);
  if (!nested && !top) return [{ type: "text", text: JSON.stringify(output) }];

  const override = Number(process.env.HYPO_BRIDGE_INLINE_IMAGE_MAX_BYTES?.trim() || undefined);
  const limit = Number.isSafeInteger(override) && override >= 0 ? override : MCP_INLINE_IMAGE_MAX_BYTES;
  const blocks: CoreToolContent[] = [];
  const fileId = item?.id ?? outer?.file_id ?? outer?.id;
  const attachment = ({ data, mime_type }: ImagePayload) => {
    const bytes = Buffer.from(data, "base64");
    if (bytes.length <= limit) {
      blocks.push({ type: "image", data, mimeType: mime_type });
      return { mime_type, attached_as_image_block: true };
    }
    const unloaded = { mime_type, attached_as_image_block: false, image_not_loaded: true };
    try {
      return {
        ...unloaded,
        local_path: stageMcpImage(bytes, mime_type, fileId, mediaDir),
        next_action: "图片超过 MCP 内联上限，尚未进入视觉上下文；必须立即调用 read_file 读取 local_path 查看真实画面后再作答，未看图前禁止猜测内容或声称模糊看不清。",
      };
    } catch {
      return {
        ...unloaded,
        next_action: "图片写入本地文件失败，尚未进入视觉上下文。请如实说明本次未能读取图片，未看图前禁止猜测内容或声称模糊看不清。",
      };
    }
  };

  const sanitized = { ...outer };
  const nestedAttachment = nested && attachment(nested);
  if (nestedAttachment) sanitized.item = { ...item, data: { ...data, image: nestedAttachment } };
  if (top) {
    sanitized.image = nested && top.data === nested.data && top.mime_type === nested.mime_type
      ? nestedAttachment : attachment(top);
  }
  return [{ type: "text", text: JSON.stringify(sanitized) }, ...blocks];
}

export function coreTools(
  kind: NodeKind, catalog: CoreTool[],
  invoke: (name: string, id: string, input: unknown, signal?: AbortSignal) => Promise<unknown>,
): ToolDefinition[] {
  const allowed: readonly string[] = TOOLS_BY_KIND[kind];
  return catalog.filter(tool => allowed.includes(tool.name)).map(tool => ({
    name: modelName(tool.name),
    label: tool.name,
    description: tool.description,
    // Keep optional inputs such as worker.spawn's approved_ask_id on the live Core schema.
    parameters: Type.Unsafe(tool.parameters) as TSchema,
    execute: async (id, input, signal) => {
      const output = await invoke(tool.name, id, input, signal);
      return { content: formatCoreToolContent(output), details: undefined };
    },
  }));
}
