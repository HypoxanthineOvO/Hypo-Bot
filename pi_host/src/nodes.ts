import { createHash } from "node:crypto";
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { SessionManager } from "@earendil-works/pi-coding-agent";
import type { AgentSession, ModelRuntime } from "@earendil-works/pi-coding-agent";
import type { ThinkingLevel } from "@earendil-works/pi-agent-core";
import { resolveAcpRoute } from "./acp-providers.ts";
import type { AcpProvider } from "./acp-providers.ts";
import { AcpNodeSession } from "./acp-node.ts";
import type { AcpEndpointInfo, AcpPromptImage } from "./acp-node.ts";
import { AcpProcessHost, trackAcpProcessHost, untrackAcpProcessHost } from "./acp-process.ts";
import { coreTools, hasShortCoreToolDeadline, READ_ONLY_TOOLS, TOOLS_BY_KIND } from "./core-tools.ts";
import type { CoreTool, NodeKind } from "./core-tools.ts";
import type { JournalRange } from "./files.ts";
import { detectImageMimeFromBytes, formatPromptImageLabel } from "./image-mime.ts";
import type { PreviewImageMeta } from "./image-mime.ts";
import { hasRetiredRecord, Journal, privateDirectory, readPrivate, writePrivate } from "./files.ts";
import { classifyInferenceError, failedInference, makeSession, usableFallbacks } from "./sdk.ts";

export const SESSION_REF = /^pi_[a-f0-9]{32}$/;
export const safeId = (value: unknown): value is string =>
  typeof value === "string" && /^[a-zA-Z0-9_-]{1,160}$/.test(value);

const MAX_DIRECT_PROMPT_IMAGES = 4;
const MAX_DIRECT_PROMPT_IMAGE_BYTES = 2 * 1024 * 1024;
const MAX_DIRECT_PROMPT_TOTAL_BYTES = 6 * 1024 * 1024;
const DIRECT_PROMPT_IMAGE_MIME_TYPES = new Set(["image/png", "image/jpeg", "image/webp"]);

export interface NodeSpec {
  ref: string;
  node_id: string;
  node_kind: NodeKind;
  model: string;
  core_endpoint: string;
  bootstrap: { instructions: string; [key: string]: unknown };
  tools: CoreTool[];
  max_steps?: number | null;
  bootstrap_fingerprint?: string;
}

export interface NodeContextUsage {
  used: number;
  size: number;
  ratio: number;
  updated_at?: string;
}

export interface NodeHostOptions {
  skillIndex?: () => string;
  hostEndpoint?: AcpEndpointInfo;
  fallbackModels?: readonly string[];
  compactionTriggerTokens?: number;
  agyBinary?: string;
  acpProviders?: AcpProvider[];
  promptIdleTimeoutMs?: number;
  promptSilenceTimeoutMs?: number;
  promptMaxTimeoutMs?: number;
  acpProcessHost?: AcpProcessHost;
}

export interface Delivery {
  id: string;
  node_id: string;
  [key: string]: unknown;
}

type EventType = "assistant_text" | "tool_call" | "turn_end" | "error";
interface Output {
  seq: number;
  session_ref: string;
  dlv_id: string;
  type: EventType;
  data: Record<string, unknown>;
}
type RecordEntry = {
  type: "accepted"; delivery: Delivery; recovery_note?: string; thinking_level?: ThinkingLevel; generation?: number;
}
  | { type: "started"; dlv_id: string }
  | { type: "event"; event: Output }
  | { type: "retired" };
type State = "queued" | "started" | "finished" | "interrupted";
type Acceptance = Extract<RecordEntry, { type: "accepted" }>;
interface DeliveryState {
  state: State;
  attempts?: number;
  usedTool?: boolean;
  sentReply?: boolean;
  handedOff?: boolean;
  accepted?: Acceptance;
}
interface Pending {
  dlv_id: string;
  reason?: string;
  steps: number;
  imagePrefetchAbort?: AbortController;
  done?: Promise<void>;
  thinkingLevel?: ThinkingLevel;
}

type ArchiveReadImage = { data?: unknown; mime_type?: unknown };
type ArchiveReadImageResult = {
  item?: { data?: PreviewImageMeta & { image?: ArchiveReadImage } };
  image?: ArchiveReadImage;
  name?: unknown;
};

function deliveryImageIds(delivery: Delivery): string[] {
  const ids = new Set<string>();
  if (Array.isArray(delivery.events)) {
    for (const event of delivery.events) {
      if (!Array.isArray(event?.content)) continue;
      for (const part of event.content) {
        if (part?.type !== "image" || !safeId(part.file_id)) continue;
        ids.add(part.file_id);
        if (ids.size === MAX_DIRECT_PROMPT_IMAGES) return [...ids];
      }
    }
  }
  return [...ids];
}

export class CoreToolError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

function isRetryableImReply(delivery: Delivery): boolean {
  const { tags, reply_place } = delivery;
  if (delivery.expect !== "reply" || typeof reply_place !== "string") return false;
  const channel = reply_place.split(":", 1)[0];
  if (!["wechat", "sim_wechat", "qq", "sim_qq", "tg", "sim_tg"].includes(channel)) return false;
  if (!tags || typeof tags !== "object") return false;
  const fromOwner = "from_owner" in tags && tags.from_owner === true;
  const toAssistant = "to_assistant" in tags && tags.to_assistant === true;
  return fromOwner || toAssistant;
}

function isRetryableInterrupted(delivery: Delivery): boolean {
  return delivery.expect === "task" || isRetryableImReply(delivery);
}

function isReplyOutboxInput(input: unknown): boolean {
  if (!input || typeof input !== "object") return false;
  const kind = (input as { kind?: unknown }).kind;
  return kind === undefined || kind === "say" || kind === "file";
}

export class NodeSession {
  readonly spec: NodeSpec;
  private dir: string;
  private agentDir: string;
  private runtime: ModelRuntime;
  private hostOpts: NodeHostOptions;
  private journal: Journal<RecordEntry>;
  private deliveries = new Map<string, DeliveryState>();
  private queued = new Set<string>();
  private eventRanges: JournalRange[] = [];
  private initializing?: Promise<AgentSession>;
  private session?: AgentSession;
  private lastSkillIndex?: string;
  private fallbackSessions = new Map<string, AgentSession>();
  private fallbackSkillIndices = new Map<string, string>();
  private acpSession?: AcpNodeSession;
  private acpSkillIndex?: string;
  private active?: Pending;
  retired = false;

  constructor(
    spec: NodeSpec, dir: string, agentDir: string, runtime: ModelRuntime, hostOpts: NodeHostOptions = {},
  ) {
    this.spec = spec;
    this.dir = dir;
    this.agentDir = agentDir;
    this.runtime = runtime;
    this.hostOpts = hostOpts;
    this.journal = new Journal(join(dir, "events.jsonl"));
    for (const [record, range] of this.journal.recover()) this.apply(record, range);
    if (this.retired) return;
    for (const [id, item] of this.deliveries) {
      if (item.state === "started") this.emit(id, "error", { reason: "interrupted" });
    }
    this.pump();
  }

  private get acpRoute() {
    return resolveAcpRoute(this.spec.model, this.hostOpts.acpProviders, this.hostOpts.agyBinary);
  }

  private get isAcp(): boolean {
    return this.acpRoute !== undefined;
  }

  private apply(record: RecordEntry, range: JournalRange): void {
    switch (record.type) {
      case "accepted": {
        const { id, attempts } = record.delivery;
        this.deliveries.set(id, {
          state: "queued", attempts: typeof attempts === "number" ? attempts : undefined, accepted: record,
        });
        this.queued.add(id);
        break;
      }
      case "started":
        this.queued.delete(record.dlv_id);
        this.deliveries.get(record.dlv_id)!.state = "started";
        break;
      case "event": {
        const event = record.event;
        if (event.seq !== this.eventRanges.length + 1) throw new Error("Pi Host event sequence is corrupt");
        this.eventRanges.push(range);
        const item = this.deliveries.get(event.dlv_id)!;
        if (event.type === "tool_call") {
          const toolName = typeof event.data.name === "string" ? event.data.name : "";
          if (!READ_ONLY_TOOLS.has(toolName)) item.usedTool = true;
        }
        if (event.type === "turn_end" || event.type === "error") {
          // A tool may already have produced a side effect, even without a recorded result.
          const retryable = event.type === "error" && event.data.reason === "interrupted" &&
            !item.usedTool && isRetryableInterrupted(item.accepted!.delivery);
          this.queued.delete(event.dlv_id);
          delete item.accepted;
          item.state = retryable ? "interrupted" : "finished";
        }
        break;
      }
      case "retired":
        this.retired = true;
    }
  }

  private save(record: RecordEntry): void {
    // Reserve sequence numbers and delivery IDs synchronously. Publish snapshots only after flush.
    this.apply(record, this.journal.append(record));
  }

  private emit(id: string, type: EventType, data: Output["data"] = {}): void {
    this.save({ type: "event", event: {
      seq: this.eventRanges.length + 1, session_ref: this.spec.ref, dlv_id: id, type, data,
    } });
  }

  get status(): "missing" | "busy" | "idle" {
    if (this.journal.failed) throw new Error("Pi Host journal needs recovery");
    return this.retired ? "missing" : this.active ? "busy" : "idle";
  }

  get contextUsage(): NodeContextUsage | undefined {
    if (this.acpSession) return this.acpSession.getContextUsage();
    return this.piSdkContextUsage();
  }

  private piSdkContextUsage(): NodeContextUsage | undefined {
    const session = this.session;
    if (!session) return undefined;
    if (typeof session.getContextUsage === "function") {
      const usage = session.getContextUsage();
      if (!usage || usage.tokens === null) return undefined;
      if (typeof usage.tokens === "number" && Number.isFinite(usage.tokens) && usage.tokens >= 0 &&
          typeof usage.contextWindow === "number" && Number.isFinite(usage.contextWindow) && usage.contextWindow > 0) {
        return {
          used: usage.tokens,
          size: usage.contextWindow,
          ratio: usage.tokens / usage.contextWindow,
        };
      }
      return undefined;
    }
    const size = session.model?.contextWindow;
    if (typeof size !== "number" || !Number.isFinite(size) || size <= 0) return undefined;
    for (let i = session.messages.length - 1; i >= 0; i -= 1) {
      const message = session.messages[i];
      if (message.role !== "assistant" || message.stopReason === "error" || message.stopReason === "aborted") continue;
      const usage = message.usage;
      if (!usage) continue;
      const used = usage.totalTokens || (usage.input + usage.output + usage.cacheRead + usage.cacheWrite);
      if (typeof used === "number" && Number.isFinite(used) && used > 0) {
        return { used, size, ratio: used / size };
      }
    }
    return undefined;
  }

  get lastActivity(): number | undefined {
    return this.isAcp ? this.acpSession?.lastActivity : undefined;
  }

  // 预热底层会话（ACP 会恢复或新建），返回模型记忆所在的会话代次；非 ACP 会话以转录文件为记忆，恒为 1。
  async warm(): Promise<number> {
    if (!this.isAcp) return 1;
    const acp = this.getOrCreateAcpSession();
    if (!this.active) await acp.ensureReady();
    return acp.generation;
  }

  async has(id: string): Promise<"absent" | "running" | "finished" | "interrupted"> {
    const state = this.retired ? undefined : this.deliveries.get(id)?.state;
    await this.journal.flush();
    return state === "queued" || state === "started" ? "running" : state ?? "absent";
  }

  async events(after: number): Promise<Output[] | null> {
    const page = after <= this.eventRanges.length ? this.eventRanges.slice(after, after + 256) : null;
    await this.journal.flush();
    if (!page) return null;
    return (await this.journal.read(page)).map((record, index) => {
      if (record.type !== "event" || record.event.seq !== after + index + 1) {
        throw new Error("Pi Host event sequence is corrupt");
      }
      return record.event;
    });
  }

  submit(delivery: Delivery, recoveryNote?: string, thinkingLevel?: ThinkingLevel, generation?: number): Promise<void> {
    const existing = this.deliveries.get(delivery.id);
    if (!existing || (existing.state === "interrupted" && existing.attempts !== undefined &&
        typeof delivery.attempts === "number" && delivery.attempts > existing.attempts)) {
      this.save({ type: "accepted", delivery, recovery_note: recoveryNote, thinking_level: thinkingLevel, generation });
      this.pump();
    }
    // A duplicate request can arrive before the original acceptance is durable.
    return this.journal.flush();
  }

  private pump(): void {
    if (this.retired || this.active || this.journal.failed) return;
    const id = this.queued.values().next().value;
    if (id === undefined) return;
    const item = this.deliveries.get(id)!.accepted!;
    const active: Pending = { dlv_id: id, steps: 0, thinkingLevel: item.thinking_level };
    this.active = active;
    this.save({ type: "started", dlv_id: id });
    active.done = this.journal.flush().then(() => this.run(active, item)).finally(() => {
      this.active = undefined;
      this.pump();
    });
    // The pump also runs without an HTTP caller on recovery. Failed journals stay fenced until restart.
    void active.done.catch(() => {});
  }

  private readSkillIndex(): string {
    return this.hostOpts.skillIndex?.() ?? "";
  }

  private formatDeliveryPrompt(
    basePrompt: string, currentSkillIndex: string, lastSkillIndex: string | undefined,
  ): string {
    if (currentSkillIndex && currentSkillIndex !== lastSkillIndex) {
      return `[技能目录已更新，以最新目录为准]\n${currentSkillIndex}\n\n${basePrompt}`;
    }
    return basePrompt;
  }

  private buildSystemPrompt(forAcp: boolean, skillIndex = ""): string {
    const { instructions, guides: _guides, ...metadata } = this.spec.bootstrap;
    const bridgeNote = forAcp
      ? "你通过 hypo_core MCP 工具完成所有查消息、查档案、查业务系统、转交、派工和发消息（工具名以双下划线替代点，例如 outbox__send 对应 outbox.send）。不要直接读写本地数据库或绕过核心工具。以下是当前节点启动资料，以本次派送为准："
      : "以下是当前节点的启动资料。以本次派送为准。Core 工具在模型中的名称以双下划线替代点，例如 outbox.send 对应 outbox__send。";
    const parts = [instructions, bridgeNote, JSON.stringify(metadata)];
    if (skillIndex) parts.push(skillIndex);
    return parts.join("\n\n");
  }

  private async createSession(
    modelRoute = this.spec.model, transcriptName = "pi.jsonl", skillIndex = this.readSkillIndex(),
  ): Promise<AgentSession> {
    const { node_kind } = this.spec;
    const transcript = join(this.dir, transcriptName);
    const sessionManager = existsSync(transcript) ? SessionManager.open(transcript, this.dir) :
      SessionManager.create(this.dir, this.dir);
    sessionManager.setSessionFile(transcript);
    return makeSession({
      cwd: this.dir, agentDir: this.agentDir, modelRuntime: this.runtime, modelRoute,
      sessionManager, thinkingLevel: node_kind === "director" ? "medium" : "low",
      systemPrompt: this.buildSystemPrompt(false, skillIndex),
      tools: coreTools(node_kind, this.spec.tools, this.invoke.bind(this)),
      compactionTriggerTokens: this.hostOpts.compactionTriggerTokens,
    });
  }

  private getOrCreateAcpSession(initialSkillIndex?: string): AcpNodeSession {
    if (!this.acpSession) {
      if (!this.hostOpts.hostEndpoint) throw new Error("Pi Host endpoint unavailable for ACP bridge");
      const route = this.acpRoute;
      if (!route) throw new Error("Pi Host ACP model route is unavailable");
      const allowed: readonly string[] = TOOLS_BY_KIND[this.spec.node_kind];
      const skillIndex = initialSkillIndex ?? this.readSkillIndex();
      this.acpSkillIndex = skillIndex;
      this.acpSession = new AcpNodeSession({
        nodeKind: this.spec.node_kind,
        ref: this.spec.ref,
        dir: this.dir,
        modelId: route.modelId,
        systemPrompt: this.buildSystemPrompt(true, skillIndex),
        tools: this.spec.tools.filter(tool => allowed.includes(tool.name)),
        maxSteps: this.spec.max_steps,
        hostEndpoint: this.hostOpts.hostEndpoint,
        provider: route.provider,
        promptIdleTimeoutMs: this.hostOpts.promptIdleTimeoutMs,
        promptSilenceTimeoutMs: this.hostOpts.promptSilenceTimeoutMs,
        promptMaxTimeoutMs: this.hostOpts.promptMaxTimeoutMs,
        processHost: this.hostOpts.acpProcessHost,
      });
    }
    return this.acpSession;
  }

  private async runPiSdkTurn(
    session: AgentSession, active: Pending, promptText: string, thinkingLevel?: ThinkingLevel,
  ): Promise<{ ok: boolean; errorReason: string }> {
    let unsubscribe: (() => void) | undefined;
    let capturedError: string | undefined;
    const adjustable = session as AgentSession & {
      setThinkingLevel?: (level: ThinkingLevel) => void;
    };
    const baseLevel: ThinkingLevel = this.spec.node_kind === "director" ? "medium" : "low";
    const changed = thinkingLevel !== undefined && thinkingLevel !== baseLevel && adjustable.setThinkingLevel;
    try {
      if (changed) adjustable.setThinkingLevel!(thinkingLevel);
      unsubscribe = session.subscribe(event => {
        if (event.type === "turn_start" && this.spec.max_steps != null &&
            ++active.steps > this.spec.max_steps && !active.reason) {
          active.reason = "step_limit";
          void session.abort().catch(() => {});
        }
        if (event.type === "message_end" && event.message.role === "assistant") {
          if (event.message.stopReason === "error" || event.message.stopReason === "aborted") {
            const detected = classifyInferenceError(event.message.errorMessage, "inference_failed");
            if (detected !== "inference_failed") capturedError = detected;
          } else {
            const text = event.message.content.filter(part => part.type === "text").map(part => part.text).join("");
            if (text) this.emit(active.dlv_id, "assistant_text", { text });
          }
        }
      });
      await session.prompt(promptText, { expandPromptTemplates: false });
      const ok = !active.reason && !failedInference(session);
      return { ok, errorReason: ok ? "ok" : (capturedError ?? this.lastSessionErrorReason(session)) };
    } finally {
      if (changed) adjustable.setThinkingLevel!(baseLevel);
      unsubscribe?.();
    }
  }

  private lastSessionErrorReason(session?: AgentSession, defaultCode = "inference_failed"): string {
    const last = session?.messages.findLast(message => message.role === "assistant");
    return classifyInferenceError(last?.errorMessage, defaultCode);
  }

  private resolveFallbackTranscript(modelRoute: string): string {
    const hashed = `pi-fallback-${createHash("sha256").update(modelRoute).digest("hex").slice(0, 8)}.jsonl`;
    if (existsSync(join(this.dir, hashed))) return hashed;
    const legacy = "pi-fallback.jsonl";
    const legacyPath = join(this.dir, legacy);
    if (!existsSync(legacyPath)) return hashed;
    try {
      let lastRoute: string | undefined;
      for (const line of readFileSync(legacyPath, "utf8").split("\n")) {
        if (!line.trim()) continue;
        const entry = JSON.parse(line) as { type?: unknown; provider?: unknown; modelId?: unknown };
        if (entry.type === "model_change" && typeof entry.provider === "string" && typeof entry.modelId === "string") {
          lastRoute = `${entry.provider}/${entry.modelId}`;
        }
      }
      if (lastRoute === modelRoute) return legacy;
    } catch {
      // Ignore corrupt/unreadable legacy header and open a clean hashed transcript instead.
    }
    return hashed;
  }

  private async prefetchPromptImages(active: Pending, fileIds: string[]) {
    const images: AcpPromptImage[] = [];
    const attachedLabels: string[] = [];
    const skippedOversized: string[] = [];
    let hasScaledPreview = false;
    let totalBytes = 0;
    const controller = active.imagePrefetchAbort = new AbortController();
    for (const [index, fileId] of fileIds.entries()) {
      if (controller.signal.aborted) break;
      try {
        const result = await this.invoke("archive.read", `prefetch_${active.dlv_id}_${index}`,
          { id: fileId }, controller.signal) as ArchiveReadImageResult | null;
        const item = result?.item?.data;
        const image = item?.image ?? result?.image;
        const data = image?.data;
        const mimeType = image?.mime_type;
        if (typeof data !== "string" || typeof mimeType !== "string" || !DIRECT_PROMPT_IMAGE_MIME_TYPES.has(mimeType)) {
          continue;
        }
        if (data.length > 4 * Math.ceil(MAX_DIRECT_PROMPT_IMAGE_BYTES / 3)) {
          skippedOversized.push(fileId);
          continue;
        }
        const raw = Buffer.from(data, "base64");
        const detectedMime = detectImageMimeFromBytes(raw);
        if (raw.length === 0 || raw.length > MAX_DIRECT_PROMPT_IMAGE_BYTES ||
            (detectedMime !== null && detectedMime !== mimeType)) {
          if (raw.length > MAX_DIRECT_PROMPT_IMAGE_BYTES) skippedOversized.push(fileId);
          continue;
        }
        if (totalBytes + raw.length > MAX_DIRECT_PROMPT_TOTAL_BYTES) break;
        totalBytes += raw.length;
        images.push({ data, mimeType });
        const { label, isScaledPreview } = formatPromptImageLabel(fileId, item, result?.name);
        if (isScaledPreview) hasScaledPreview = true;
        attachedLabels.push(label);
      } catch {
        // Attachment reads are best-effort. The delivery still carries the original file references.
      }
    }
    return { images, attachedLabels, skippedOversized, hasScaledPreview };
  }

  private async runAcpTurn(active: Pending, delivery: Delivery, promptText: string, generation?: number) {
    const acp = this.getOrCreateAcpSession();
    if (generation !== undefined) {
      await acp.ensureReady();
      if (acp.generation !== generation) {
        // Core 按旧会话的记忆只发了增量上下文；底层会话已换，先提示模型查清前文再答。
        promptText = "[底层会话刚刚重建，之前的对话记忆已经丢失，本次上下文可能只有增量。" +
          "回答前先用 context.messages 查看本会话近期消息，不要凭空猜测前文。]\n" + promptText;
      }
    }
    const allowed: readonly string[] = TOOLS_BY_KIND[this.spec.node_kind];
    const fileIds = allowed.includes("archive.read") ? deliveryImageIds(delivery) : [];
    if (!fileIds.length) return acp.prompt(promptText);

    await acp.ensureReady();
    if (active.reason || this.retired) return;
    if (!acp.supportsPromptImages()) return acp.prompt(promptText);

    const { images, attachedLabels, skippedOversized, hasScaledPreview } = await this.prefetchPromptImages(active, fileIds);
    if (active.reason || this.retired) return;
    if (!images.length || !acp.supportsPromptImages()) {
      if (skippedOversized.length) {
        promptText += `\n\n[以下图片超过轻量预览体积上限未直接内联，如需查看请通过原图/附件读取接口处理：${skippedOversized.join("、")}]`;
      }
      return acp.prompt(promptText);
    }

    const oversizedNote = skippedOversized.length
      ? `\n[以下图片超过轻量预览体积上限未直接内联：${skippedOversized.join("、")}]`
      : "";
    const acpPromptText = hasScaledPreview
      ? promptText +
        `\n\n[随本条派送已直接附带以下图片，其中标注为等比缩放预览版的图片为轻量预览版（未裁剪），如需看清小字或细节请调用原图/附件读取接口：${attachedLabels.join("、")}]${oversizedNote}`
      : promptText +
        `\n\n[随本条派送已直接附带以下图片，画面已进入视觉上下文，无需重复调用 archive.read 或 read_file 查看：${attachedLabels.join("、")}]${oversizedNote}`;
    try {
      return await acp.prompt(acpPromptText, images);
    } catch (error) {
      if (active.reason || this.retired || this.deliveries.get(active.dlv_id)?.usedTool) throw error;
      if (classifyInferenceError(error) === "upstream_auth") throw error;
      return acp.prompt(promptText);
    }
  }

  private needsReplyNudge(delivery: Delivery, entry?: DeliveryState): boolean {
    if (entry?.sentReply || entry?.handedOff) return false;
    if (delivery.expect !== "reply" || delivery.optional_chime_in === true) return false;
    const place = delivery.reply_place;
    if (typeof place !== "string" || !place || place.startsWith("comms:")) return false;
    const allowed: readonly string[] = TOOLS_BY_KIND[this.spec.node_kind];
    return allowed.includes("outbox.send") && this.spec.tools.some(tool => tool.name === "outbox.send");
  }

  private async run(
    active: Pending, item: { delivery: Delivery; recovery_note?: string; generation?: number },
  ): Promise<void> {
    const currentSkillIndex = this.readSkillIndex();
    const basePrompt = "当前派送：\n" + (item.recovery_note ?? "") + JSON.stringify(item.delivery);
    let primaryOk = false;
    let primaryErrorReason = "inference_failed";
    let completedSession: { kind: "acp" } | { kind: "pi"; session: AgentSession } | undefined;
    try {
      if (this.isAcp) {
        if (!active.reason && !this.retired) {
          this.getOrCreateAcpSession(currentSkillIndex);
          const promptText = this.formatDeliveryPrompt(basePrompt, currentSkillIndex, this.acpSkillIndex);
          const turn = await this.runAcpTurn(active, item.delivery, promptText, item.generation);
          if (turn?.hitStepLimit) {
            active.reason ??= "step_limit";
          } else if (turn) {
            if (turn.text.trim()) this.emit(active.dlv_id, "assistant_text", { text: turn.text });
            primaryOk = !active.reason && !this.retired;
            if (primaryOk) {
              if (currentSkillIndex) this.acpSkillIndex = currentSkillIndex;
              completedSession = { kind: "acp" };
            }
          }
        }
      } else {
        const session = this.session ?? await (this.initializing ??= this.createSession(
          this.spec.model, "pi.jsonl", currentSkillIndex,
        ).then(s => {
          this.session = s;
          this.lastSkillIndex = currentSkillIndex;
          return s;
        }));
        if (!active.reason && !this.retired) {
          const promptText = this.formatDeliveryPrompt(basePrompt, currentSkillIndex, this.lastSkillIndex);
          const turn = await this.runPiSdkTurn(session, active, promptText, active.thinkingLevel);
          primaryOk = turn.ok;
          if (primaryOk) {
            if (currentSkillIndex) this.lastSkillIndex = currentSkillIndex;
            completedSession = { kind: "pi", session };
          }
          if (!turn.ok) {
            primaryErrorReason = turn.errorReason;
          }
        }
      }
    } catch (error) {
      primaryOk = false;
      primaryErrorReason = classifyInferenceError(error);
      if (!this.session) this.initializing = undefined;
    }

    // Automatic cross-provider fallback only before any side-effecting tool has run.
    if (!primaryOk && !active.reason && !this.retired) {
      if (this.isAcp) {
        await this.acpSession?.abort().catch(() => {});
      }
      const entry = this.deliveries.get(active.dlv_id);
      const candidates = entry?.usedTool
        ? []
        : usableFallbacks(this.runtime, this.spec.model, (this.hostOpts.fallbackModels ?? [])
          .filter(route => !resolveAcpRoute(route, this.hostOpts.acpProviders, this.hostOpts.agyBinary)));
      let recovered = false;
      for (const fallback of candidates) {
        if (active.reason || this.retired || entry?.usedTool) break;
        const transcriptName = this.resolveFallbackTranscript(fallback);
        try {
          let session = this.fallbackSessions.get(fallback);
          if (!session) {
            session = await this.createSession(fallback, transcriptName, currentSkillIndex);
            this.fallbackSessions.set(fallback, session);
            this.fallbackSkillIndices.set(fallback, currentSkillIndex);
          }
          const fallbackBase = this.formatDeliveryPrompt(basePrompt, currentSkillIndex, this.fallbackSkillIndices.get(fallback));
          const fallbackPromptText =
            `[系统降级提示] 主模型（${this.spec.model}）当前不可用（原因：${primaryErrorReason}），` +
            `本轮已自动切换至备用模型（${fallback}）兜底处理。如果本次是对本人（主人）回复，` +
            `请在回复开头用一句简短自然的话说明主模型故障原因以及当前由 ${fallback} 接管，` +
            `再正常完成回答或排查；对外（非本人）不要暴露内部模型故障细节。\n\n${fallbackBase}`;
          active.steps = 0;
          const turn = await this.runPiSdkTurn(session, active, fallbackPromptText, active.thinkingLevel);
          if (turn.ok) {
            if (currentSkillIndex) this.fallbackSkillIndices.set(fallback, currentSkillIndex);
            recovered = true;
            completedSession = { kind: "pi", session };
            break;
          }
        } catch {
          // Try next configured fallback model unless a side-effecting tool already ran.
        }
      }
      if (!recovered && !active.reason) {
        active.reason = "inference_failed";
      }
    }

    // One-shot nudge when a required reply turn finished without calling outbox.send.
    if (completedSession && !active.reason && !this.retired && !item.recovery_note &&
        this.needsReplyNudge(item.delivery, this.deliveries.get(active.dlv_id))) {
      const replyPlace = String(item.delivery.reply_place);
      const nudgePrompt =
        `[系统提醒] 本次派送要求在原会话（${replyPlace}）回复，但你刚才未成功调用 outbox.send（普通文字输出只作内部记录，对方看不到）。` +
        `如果你已有答复内容，请立刻调用 outbox.send（target={"place": ${JSON.stringify(replyPlace)}}, kind="say", content=[{"type":"text","text":"..."}]）发出；` +
        `如果核实后确认确实无需外发（例如本人已在原会话自行回复），请简短说明原因后直接结束。`;
      try {
        if (completedSession.kind === "acp") {
          const acp = this.getOrCreateAcpSession();
          const nudgeTurn = await acp.prompt(nudgePrompt);
          if (nudgeTurn?.hitStepLimit) {
            active.reason ??= "step_limit";
          } else if (nudgeTurn?.text.trim()) {
            this.emit(active.dlv_id, "assistant_text", { text: nudgeTurn.text });
          }
        } else {
          await this.runPiSdkTurn(completedSession.session, active, nudgePrompt, active.thinkingLevel);
        }
      } catch {
        // Best-effort nudge: still emit turn_end so Core's check_reply records no_reply_anomaly if unsent.
      }
    }

    if (active.reason || this.retired) this.emit(active.dlv_id, "error", { reason: active.reason ?? "retired" });
    else this.emit(active.dlv_id, "turn_end");
    await this.journal.flush();
  }

  async invoke(name: string, id: string, input: unknown, signal?: AbortSignal): Promise<unknown> {
    const active = this.active;
    const allowed: readonly string[] = TOOLS_BY_KIND[this.spec.node_kind];
    if (!active || active.reason || this.retired || !allowed.includes(name) || signal?.aborted ||
        this.deliveries.get(active.dlv_id)?.state !== "started") {
      throw new CoreToolError(409, "unavailable", "Core tool is unavailable for this turn");
    }
    this.emit(active.dlv_id, "tool_call", { name, tool_call_id: id });
    if (this.isAcp) this.acpSession?.toolStarted();
    try {
      if (!READ_ONLY_TOOLS.has(name)) {
        await this.journal.flush();
        if (active !== this.active || active.reason || this.retired || signal?.aborted ||
            this.deliveries.get(active.dlv_id)?.state !== "started") {
          throw new CoreToolError(409, "unavailable", "Core tool is unavailable for this turn");
        }
      }
      const body = JSON.stringify({ name, tool_call_id: id, dlv_id: active.dlv_id, arguments: input });
      const token = readPrivate(join(this.dir, "node.key")).trim();
      const deadline = AbortSignal.timeout(hasShortCoreToolDeadline(name) ? 30_000 : 120_000);
      let response: Response;
      let responseBody: string;
      try {
        response = await fetch(this.spec.core_endpoint + "/v1/tools/call", {
          method: "POST",
          headers: { authorization: "Bearer " + token, "content-type": "application/json" },
          body,
          signal: signal ? AbortSignal.any([signal, deadline]) : deadline,
          redirect: "error",
        });
        responseBody = await response.text();
      } catch (error) {
        const cause = error instanceof Error && error.cause instanceof Error ? error.cause : error;
        const code = cause instanceof Error && "code" in cause && typeof cause.code === "string"
          ? cause.code : cause instanceof Error ? cause.name : "unavailable";
        const message = cause instanceof Error ? cause.message : "Core tool transport failed";
        throw new CoreToolError(deadline.aborted ? 504 : 502, code, message);
      }
      let result;
      try {
        result = JSON.parse(responseBody);
      } catch {
        if (response.ok) throw new CoreToolError(502, "invalid_response", "Core tool returned invalid JSON");
      }
      if (!response.ok) {
        throw new CoreToolError(response.status,
          typeof result?.code === "string" ? result.code : "upstream_error",
          typeof result?.message === "string" ? result.message : response.statusText || "Core tool request failed");
      }
      if (!(result && typeof result === "object" && "code" in result)) {
        const entry = this.deliveries.get(active.dlv_id);
        if (entry) {
          if (name === "outbox.send" && isReplyOutboxInput(input)) entry.sentReply = true;
          if (name === "route.handoff") entry.handedOff = true;
        }
      }
      return result;
    } finally {
      if (this.isAcp) this.acpSession?.toolFinished();
    }
  }

  async cancel(id: string, reason = "cancelled"): Promise<"cancelled" | "not_running"> {
    const entry = this.deliveries.get(id);
    if (!entry || entry.state === "finished" || entry.state === "interrupted") {
      await this.journal.flush();
      return "not_running";
    }
    if (entry.state === "queued") {
      this.emit(id, "error", { reason });
      await this.journal.flush();
    } else if (this.active?.dlv_id === id) {
      const active = this.active;
      active.reason ??= reason;
      active.imagePrefetchAbort?.abort();
      await Promise.allSettled([
        this.acpSession?.abort(),
        this.session?.abort(),
        ...[...this.fallbackSessions.values()].map(session => session.abort()),
      ]);
      await active.done;
    }
    return "cancelled";
  }

  async retire(): Promise<void> {
    if (!this.retired) this.save({ type: "retired" });
    if (this.active) await this.cancel(this.active.dlv_id, "retired");
    await this.journal.flush();
    this.acpSession?.dispose();
    this.session?.dispose();
    for (const session of this.fallbackSessions.values()) session.dispose();
    this.fallbackSessions.clear();
    this.fallbackSkillIndices.clear();
  }

  async stop(): Promise<void> {
    // Freeze admissions during shutdown while preserving queued records for the next process.
    this.retired = true;
    if (this.active) await this.cancel(this.active.dlv_id, "interrupted").catch(() => {});
    await this.journal.flush().catch(() => {});
    this.acpSession?.dispose();
    this.session?.dispose();
    for (const session of this.fallbackSessions.values()) session.dispose();
    this.fallbackSessions.clear();
    this.fallbackSkillIndices.clear();
  }
}

export class NodeSessions {
  private sessions = new Map<string, NodeSession>();
  private retired = new Set<string>();
  private dir: string;
  private agentDir: string;
  private runtime: ModelRuntime;
  private hostOpts: NodeHostOptions;

  private ownedAcpHost?: AcpProcessHost;

  constructor(dataDir: string, agentDir: string, runtime: ModelRuntime, hostOpts: NodeHostOptions = {}) {
    this.agentDir = agentDir;
    this.runtime = runtime;
    if (!hostOpts.acpProcessHost) {
      this.ownedAcpHost = trackAcpProcessHost(new AcpProcessHost());
      hostOpts = { ...hostOpts, acpProcessHost: this.ownedAcpHost };
    }
    this.hostOpts = hostOpts;
    this.dir = join(dataDir, "nodes");
    privateDirectory(this.dir);
    for (const ref of readdirSync(this.dir).filter(item => SESSION_REF.test(item))) {
      const dir = join(this.dir, ref);
      const config = join(dir, "session.json");
      if (!existsSync(config)) continue;
      if (hasRetiredRecord(join(dir, "events.jsonl"))) {
        this.retired.add(ref);
        continue;
      }
      const session = new NodeSession(JSON.parse(readFileSync(config, "utf8")), dir, agentDir, runtime, hostOpts);
      if (session.retired) this.retired.add(ref);
      else this.sessions.set(ref, session);
    }
  }

  get(ref: string): NodeSession | undefined {
    return this.sessions.get(ref);
  }

  async retire(session: NodeSession): Promise<void> {
    await session.retire();
    this.retired.add(session.spec.ref);
    this.sessions.delete(session.spec.ref);
  }

  ensure(spec: NodeSpec, nodeToken: string): NodeSession | undefined {
    if (this.retired.has(spec.ref)) return undefined;
    const prior = this.sessions.get(spec.ref);
    if (prior) return prior;
    const dir = join(this.dir, spec.ref);
    privateDirectory(dir);
    writePrivate(join(dir, "node.key"), nodeToken);
    writePrivate(join(dir, "session.json"), JSON.stringify(spec));
    const session = new NodeSession(spec, dir, this.agentDir, this.runtime, this.hostOpts);
    this.sessions.set(spec.ref, session);
    return session;
  }

  async stop(): Promise<void> {
    const stopping = Promise.all([...this.sessions.values()].map(session => session.stop()));
    let timer: ReturnType<typeof setTimeout> | undefined;
    await Promise.race([
      stopping,
      new Promise<void>(resolve => { timer = setTimeout(resolve, 1_500); timer.unref(); }),
    ]).finally(() => clearTimeout(timer));
    // 关闭仍在复用的 director 和 manager 进程及尚未回收的 chat 进程。
    if (this.ownedAcpHost) {
      untrackAcpProcessHost(this.ownedAcpHost);
      this.ownedAcpHost.closeAll();
    }
  }
}
