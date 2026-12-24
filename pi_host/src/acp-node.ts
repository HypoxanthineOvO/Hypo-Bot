import { existsSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import type { AcpProvider } from "./acp-providers.ts";
import { AcpProcessHost, trackAcpProcessHost, untrackAcpProcessHost } from "./acp-process.ts";
import type { AcpScope, AcpSessionListener, SharedAcpProcess } from "./acp-process.ts";
import { privateDirectory, writePrivate } from "./files.ts";
import { classifyInferenceError } from "./sdk.ts";
import type { CoreTool, NodeKind } from "./core-tools.ts";

export interface AcpEndpointInfo {
  socketPath?: string;
  port?: number;
  authFile?: string;
  authToken?: string;
}

export interface AcpNodeOptions {
  ref: string;
  dir: string;
  modelId: string;
  systemPrompt: string;
  tools: CoreTool[];
  nodeKind?: NodeKind;
  maxSteps?: number | null;
  hostEndpoint: AcpEndpointInfo;
  provider: AcpProvider;
  promptIdleTimeoutMs?: number;
  promptSilenceTimeoutMs?: number;
  promptMaxTimeoutMs?: number;
  // 按 provider 和节点权限隔离的 ACP 进程池；不传时本会话独占一个进程（与旧行为一致）。
  processHost?: AcpProcessHost;
}

// 模型或 ACP 进程完全没有任何事件、也没有 Core 工具在跑时，最多容忍这么久。
export const DEFAULT_ACP_SILENCE_MS = 75_000;

export interface AcpContextUsage {
  used: number;
  size: number;
  ratio: number;
  updated_at: string;
}

export interface AcpPromptImage {
  data: string;
  mimeType: string;
}

const THIS_DIR = dirname(fileURLToPath(import.meta.url));
const BRIDGE_SCRIPT = join(THIS_DIR, "core-mcp-bridge.ts");

export function detectAcpErrorBanner(text: string): { kind: "auth" | "provider"; message: string } | undefined {
  const trimmed = text.trim();
  if (!trimmed.startsWith("⚠") || trimmed.length > 1000 || /\n\s*\n/.test(trimmed)) return;
  const message = trimmed.replace(/^⚠\uFE0F?\s*/, "");
  if (/^(?:authentication expired\b|unauthenticated\b|permission_denied\b|please (?:log (?:back )?in|sign in)\b|(?:you are )?not (?:logged|signed) in(?:to)?\b|[A-Z_]+\s*\(code 40[13]\):|oauth2:\s*"?invalid_grant"?|invalid_grant\b)/i.test(message)) {
    return { kind: "auth", message };
  }
  if (/^(?:INVALID_ARGUMENT|RESOURCE_EXHAUSTED|UNAVAILABLE|INTERNAL|DEADLINE_EXCEEDED|FAILED_PRECONDITION|ABORTED|UNKNOWN)\s*\(code \d{3}\):/i.test(message)) {
    return { kind: "provider", message };
  }
}

// 登录态属于进程，任一同伴在下一轮启动前都可以清理已失效的那一代。
const authStaleEpoch = new WeakMap<SharedAcpProcess, number>();

export class AcpNodeSession implements AcpSessionListener {
  private opts: AcpNodeOptions;
  private ownHost?: AcpProcessHost;
  private process?: SharedAcpProcess;
  private readonly scope: AcpScope;
  private sessionId?: string;
  // 当前 sessionId 绑定在共享进程的哪一次拉起上；进程重拉后旧 sessionId 一律作废。
  private boundEpoch?: number;
  private wedgedEpoch?: number;
  private forceNewSession = false;
  private opening = false;
  private activePromptFail?: (err: Error) => void;
  private turnChunks: string[] = [];
  private turnSteps = 0;
  private turnSeenToolCalls = new Set<string>();
  private turnHitLimit = false;
  private turnActive = false;
  private ready?: Promise<void>;
  private promptImageSupported = false;
  private disposed = false;
  private contextUsage?: AcpContextUsage;
  private activePromptTouch?: () => void;
  private toolsInFlight = 0;
  private nativeTools = new Set<string>();
  private bridgeTools = new Set<string>();
  // 本回合是否已有工具执行完：只有工具返回之后模型再无动静，才按短静默期限判断假死。
  private toolReturned = false;
  private lastActivityAt = Date.now();
  // 底层 ACP 会话代次：每次 session/new 换掉旧会话就加一，Core 据此判断模型记忆是否已丢失。
  private sessionGeneration = 0;

  constructor(opts: AcpNodeOptions) {
    this.opts = opts;
    this.scope = { nodeKind: opts.nodeKind ?? "chat", dir: opts.dir };
  }

  private get shared(): SharedAcpProcess {
    if (this.process) return this.process;
    let host = this.opts.processHost;
    if (!host) {
      host = trackAcpProcessHost(new AcpProcessHost({ cwd: this.opts.dir }));
      this.ownHost = host;
    }
    this.process = host.get(this.opts.provider, this.scope);
    return this.process;
  }

  busy(): boolean {
    return this.turnActive || this.opening;
  }

  touchActivity(): void {
    this.lastActivityAt = Date.now();
    this.activePromptTouch?.();
  }

  toolStarted(): void {
    this.toolsInFlight += 1;
    this.touchActivity();
  }

  toolFinished(): void {
    this.toolsInFlight = Math.max(0, this.toolsInFlight - 1);
    // Core 工具经 MCP 桥执行，ACP 未必补发 completed；仅清理桥接工具记录，避免误清仍在运行的原生工具。
    if (!this.toolsInFlight) this.bridgeTools.clear();
    this.toolReturned = true;
    this.touchActivity();
  }

  get lastActivity(): number {
    return this.lastActivityAt;
  }

  get generation(): number {
    if (!this.sessionGeneration) this.sessionGeneration = this.readState().generation ?? 0;
    return this.sessionGeneration;
  }

  private readState(): { sessionId?: string; generation?: number } {
    if (!existsSync(this.stateFile)) return {};
    try {
      const saved = JSON.parse(readFileSync(this.stateFile, "utf8")) as { sessionId?: unknown; generation?: unknown };
      return {
        sessionId: typeof saved.sessionId === "string" && saved.sessionId ? saved.sessionId : undefined,
        generation: typeof saved.generation === "number" && Number.isSafeInteger(saved.generation) ? saved.generation : undefined,
      };
    } catch {
      return {};
    }
  }

  getContextUsage(): AcpContextUsage | undefined {
    return this.contextUsage;
  }

  private get stateFile(): string {
    return join(this.opts.dir, "acp-state.json");
  }

  private get toolsFile(): string {
    return join(this.opts.dir, "tools.json");
  }

  private callRpc(method: string, params: Record<string, unknown>, timeoutMs = 120_000): Promise<Record<string, unknown>> {
    return this.shared.request(method, params, timeoutMs).promise;
  }

  private callPromptRpc(params: Record<string, unknown>): Promise<Record<string, unknown>> {
    const shared = this.shared;
    // 首次响应前和 ACP 自带工具执行中按 idleMs；工具返回后若彻底无事件，按更短的 silenceMs 判断假死。
    const idleMs = this.opts.promptIdleTimeoutMs ?? 180_000;
    const silenceMs = Math.min(this.opts.promptSilenceTimeoutMs ?? DEFAULT_ACP_SILENCE_MS, idleMs);
    const maxMs = Math.max(idleMs, this.opts.promptMaxTimeoutMs ?? 600_000);
    return new Promise((resolve, reject) => {
      let idleTimer: ReturnType<typeof setTimeout> | undefined;
      let maxTimer: ReturnType<typeof setTimeout> | undefined;
      let settled = false;
      let rpcId: number | undefined;
      const cleanup = () => {
        if (idleTimer !== undefined) clearTimeout(idleTimer);
        if (maxTimer !== undefined) clearTimeout(maxTimer);
        if (this.activePromptTouch === resetIdle) this.activePromptTouch = undefined;
        if (this.activePromptFail === fail) this.activePromptFail = undefined;
      };
      const fail = (err: Error) => {
        if (settled) return;
        settled = true;
        cleanup();
        if (rpcId !== undefined) shared.forget(rpcId);
        reject(err);
      };
      const failTimeout = (message: string) => {
        if (settled) return;
        settled = true;
        cleanup();
        if (rpcId !== undefined) shared.forget(rpcId);
        void this.abort().finally(() => {
          // 假死的会话会吞掉下一次 prompt：先让它读到 cancel，再换会话或重拉进程。
          if (silent) this.retireWedged();
        });
        reject(new Error(message));
      };
      let silent = false;
      const resetIdle = () => {
        if (settled) return;
        if (idleTimer !== undefined) clearTimeout(idleTimer);
        idleTimer = undefined;
        // Core 工具执行期间由工具自身的期限兜底，不算模型静默。
        if (this.toolsInFlight > 0) return;
        const limit = this.toolReturned && !this.nativeTools.size ? silenceMs : idleMs;
        idleTimer = setTimeout(() => {
          silent = true;
          failTimeout(`ACP session/prompt silent for ${limit}ms`);
        }, limit);
      };
      this.activePromptTouch = resetIdle;
      this.activePromptFail = fail;
      resetIdle();
      maxTimer = setTimeout(() => failTimeout(`ACP session/prompt max timed out after ${maxMs}ms`), maxMs);
      const handle = shared.send("session/prompt", params);
      rpcId = handle.id;
      handle.promise.then(value => {
        if (settled) return;
        settled = true;
        cleanup();
        resolve(value);
      }, err => fail(err instanceof Error ? err : new Error(String(err))));
    });
  }

  private isBridgeToolUpdate(update: Record<string, unknown>): boolean {
    const raw = typeof update.title === "string" ? update.title : "";
    if (!raw) return false;
    if (raw.includes("hypo_core")) return true;
    return this.opts.tools.some(tool => {
      const wire = tool.name.replaceAll(".", "__");
      return raw === wire || raw === tool.name || raw.includes(wire);
    });
  }

  onUpdate(params: Record<string, unknown>): void {
    this.touchActivity();
    const update = (params.update ?? {}) as Record<string, unknown>;
    const kind = update.sessionUpdate;
    if (kind === "agent_message_chunk") {
      const content = (update.content ?? {}) as Record<string, unknown>;
      if (content.type === "text" && typeof content.text === "string") {
        this.turnChunks.push(content.text);
      }
    }
    if ((kind === "tool_call" || kind === "tool_call_update") && typeof update.toolCallId === "string") {
      const status = update.status;
      if (status === "completed" || status === "failed") {
        this.nativeTools.delete(update.toolCallId);
        this.bridgeTools.delete(update.toolCallId);
        this.toolReturned = true;
      } else if (kind === "tool_call" || status === "in_progress" || status === "pending") {
        if (this.bridgeTools.has(update.toolCallId) || this.isBridgeToolUpdate(update)) {
          this.bridgeTools.add(update.toolCallId);
          this.nativeTools.delete(update.toolCallId);
        } else {
          this.nativeTools.add(update.toolCallId);
        }
      }
      this.touchActivity();
    }
    if (kind === "tool_call" && this.turnActive && this.opts.maxSteps != null) {
      const callId = typeof update.toolCallId === "string" && update.toolCallId
        ? update.toolCallId
        : `anon_${this.turnSteps + 1}`;
      if (!this.turnSeenToolCalls.has(callId)) {
        this.turnSeenToolCalls.add(callId);
        this.turnSteps += 1;
        if (this.turnSteps > this.opts.maxSteps && !this.turnHitLimit) {
          this.turnHitLimit = true;
          void this.abort();
        }
      }
    } else if (kind === "usage_update") {
      const used = update.used;
      const size = update.size;
      if (typeof used === "number" && Number.isFinite(used) &&
          typeof size === "number" && Number.isFinite(size) && size > 0) {
        this.contextUsage = {
          used,
          size,
          ratio: used / size,
          updated_at: new Date().toISOString(),
        };
      }
    }
  }

  onPermission(_params: Record<string, unknown>): void {
    this.touchActivity();
  }

  onProcessExit(_err: Error): void {
    // 进程里的会话随进程一起没了；下次 ensureReady 会在新进程里 session/load 或 session/new。
    this.sessionId = undefined;
    this.boundEpoch = undefined;
    this.promptImageSupported = false;
  }

  private buildMcpServers(): Array<Record<string, unknown>> {
    writePrivate(this.toolsFile, JSON.stringify(this.opts.tools));
    const bridgeEnv: Array<{ name: string; value: string }> = [
      { name: "HYPO_BRIDGE_TOOLS_FILE", value: this.toolsFile },
      { name: "HYPO_BRIDGE_MEDIA_DIR", value: join(this.opts.dir, "media") },
      { name: "HYPO_BRIDGE_SESSION_REF", value: this.opts.ref },
    ];
    if (this.opts.hostEndpoint.socketPath) {
      bridgeEnv.push({ name: "HYPO_BRIDGE_HOST_SOCKET", value: this.opts.hostEndpoint.socketPath });
    } else if (this.opts.hostEndpoint.port) {
      bridgeEnv.push({ name: "HYPO_BRIDGE_HOST_PORT", value: String(this.opts.hostEndpoint.port) });
    }
    if (this.opts.hostEndpoint.authFile) {
      bridgeEnv.push({ name: "HYPO_BRIDGE_HOST_AUTH_FILE", value: this.opts.hostEndpoint.authFile });
    } else if (this.opts.hostEndpoint.authToken) {
      bridgeEnv.push({ name: "HYPO_BRIDGE_HOST_AUTH", value: this.opts.hostEndpoint.authToken });
    }
    return [{
      name: "hypo_core",
      command: process.execPath,
      args: [BRIDGE_SCRIPT],
      env: bridgeEnv,
    }];
  }

  private writeToolHooks(): void {
    const dir = join(this.opts.dir, ".agents");
    privateDirectory(dir);
    const script = join(THIS_DIR, "acp-pretool-hook.mjs");
    const kind = this.scope.nodeKind;
    const names = [
      "schedule", "manage_task", "invoke_subagent", "define_subagent", "manage_subagents",
      "run_workflow", "swarm", "send_message", "ask_question", "run_command",
    ];
    const matcher = Boolean(process.env.HYPO_EGRESS_SEAL_PORT) || kind === "chat" ? "*" : `^(${names.join("|")})$`;
    const command = `${JSON.stringify(process.execPath)} ${JSON.stringify(script)} --node-kind ${kind}` +
      ` --media-dir ${JSON.stringify(join(this.opts.dir, "media"))}`;
    const rule = { matcher, hooks: [{ type: "command", command, timeout: 15 }] };
    writePrivate(join(dir, "hooks.json"), JSON.stringify({ "hypo-node-policy": { PreToolUse: [rule] } }));
  }

  private async openSession(): Promise<void> {
    this.writeToolHooks();
    const { provider } = this.opts;
    const shared = this.shared;
    shared.attach(this);
    const capabilities = await shared.start();
    const epoch = shared.epoch;
    this.promptImageSupported = capabilities.promptImage;
    const mcpServers = this.buildMcpServers();

    const state = this.readState();
    const savedSid = state.sessionId;
    const savedGeneration = state.generation ?? (savedSid ? 1 : 0);
    this.sessionGeneration = savedGeneration;
    const forceNew = this.forceNewSession;
    this.forceNewSession = false;

    let session: Record<string, unknown> | undefined;
    if (savedSid && !forceNew && (capabilities.loadSession || provider.legacy)) {
      // 先绑定再 load：load 期间回放的历史 session/update 也带这个 sessionId。
      shared.bind(savedSid, this);
      try {
        session = await this.callRpc("session/load", {
          sessionId: savedSid,
          cwd: this.opts.dir,
          mcpServers,
        }, 25_000);
        this.sessionId = savedSid;
      } catch (err) {
        shared.unbind(savedSid, this);
        if (classifyInferenceError(err) === "upstream_auth") throw err;
        session = undefined;
      }
    }
    if (this.disposed) throw new Error("ACP session is disposed");

    if (!session) {
      session = await this.callRpc("session/new", {
        cwd: this.opts.dir,
        mcpServers,
        ...(provider.legacy ? { _meta: { antigravity: { systemPrompt: { append: this.opts.systemPrompt } } } } : {}),
      }, 30_000);
      const sid = String(session.sessionId ?? "");
      if (!sid) throw new Error("ACP session/new did not return a sessionId");
      if (shared.epoch !== epoch || !shared.running) throw new Error("ACP process exited or failed to start");
      this.sessionId = sid;
      shared.bind(sid, this);
      this.sessionGeneration = savedGeneration + 1;
      this.contextUsage = undefined;
      writePrivate(this.stateFile, JSON.stringify({ sessionId: sid, generation: this.sessionGeneration }));
    } else if (state.generation === undefined) {
      writePrivate(this.stateFile, JSON.stringify({ sessionId: this.sessionId, generation: savedGeneration }));
    }
    if (shared.epoch !== epoch || !shared.running) throw new Error("ACP process exited or failed to start");
    this.boundEpoch = epoch;
    if (this.disposed) throw new Error("ACP session is disposed");

    if (this.opts.modelId === "default" && !provider.legacy) return;
    const configOptions = Array.isArray(session.configOptions) ? session.configOptions : [];
    const modelOption = configOptions.find(option => option?.category === "model" && typeof option.id === "string");
    if (modelOption) {
      if (modelOption.currentValue !== this.opts.modelId) {
        await this.callRpc("session/set_config_option", {
          sessionId: this.sessionId, configId: modelOption.id, value: this.opts.modelId,
        }, 15_000);
      }
      return;
    }
    const models = session.models as { currentModelId?: string } | undefined;
    if (models?.currentModelId !== this.opts.modelId) {
      await this.callRpc("session/set_model", {
        sessionId: this.sessionId, modelId: this.opts.modelId,
      }, 15_000);
    }
  }

  private get sessionLive(): boolean {
    if (!this.sessionId || !this.process) return false;
    return this.boundEpoch === this.process.epoch && this.process.running;
  }

  private dropSession(): void {
    if (this.sessionId) this.shared.unbind(this.sessionId, this);
    this.sessionId = undefined;
    this.boundEpoch = undefined;
  }

  private clearAuthStale(epoch: number, err: Error): boolean {
    const shared = this.shared;
    if (authStaleEpoch.get(shared) !== epoch) return true;
    if (shared.epoch === epoch && shared.running) {
      if (this.busy() || shared.otherBusy(this)) return false;
      shared.kill(err);
    }
    authStaleEpoch.delete(shared);
    return true;
  }

  private retireAuthStale(err: Error): void {
    const shared = this.shared;
    if (!shared.running) return;
    if (!shared.otherBusy(this)) {
      authStaleEpoch.delete(shared);
      shared.kill(err);
      return;
    }
    this.dropSession();
    const epoch = shared.epoch;
    if (authStaleEpoch.get(shared) === epoch) return;
    authStaleEpoch.set(shared, epoch);
    const retry = () => {
      if (!this.clearAuthStale(epoch, err)) setTimeout(retry, 1_000).unref();
    };
    setTimeout(retry, 1_000).unref();
  }

  async ensureReady(): Promise<void> {
    if (this.disposed) throw new Error("ACP session is disposed");
    const shared = this.shared;
    const stale = authStaleEpoch.get(shared);
    if (stale !== undefined) this.clearAuthStale(stale, new Error("ACP authentication expired"));
    if (this.wedgedEpoch !== undefined) {
      if (this.wedgedEpoch === shared.epoch && shared.running) {
        // 共享常驻进程模式下只解绑并重建超时的本会话，绝不杀共享进程影响同伴记忆；独占进程模式允许重启进程。
        if (this.opts.processHost || shared.otherBusy(this)) {
          this.dropSession();
          this.forceNewSession = true;
        } else {
          shared.kill(new Error("ACP process wedged"));
        }
      }
      this.wedgedEpoch = undefined;
    }
    if (this.sessionLive) return;
    if (!this.ready) {
      this.opening = true;
      this.dropSession();
      this.ready = this.openSession().then(() => {
        this.ready = undefined;
        this.opening = false;
      }, err => {
        this.ready = undefined;
        this.opening = false;
        if (classifyInferenceError(err) === "upstream_auth") this.retireAuthStale(err);
        this.dropSession();
        throw err;
      });
    }
    await this.ready;
  }

  supportsPromptImages(): boolean {
    return this.promptImageSupported;
  }

  async prompt(text: string, images: AcpPromptImage[] = []): Promise<{ text: string; hitStepLimit: boolean }> {
    await this.ensureReady();
    if (!this.sessionId) throw new Error("ACP session unavailable");
    const promptBlocks: Array<{ type: "text"; text: string } | ({ type: "image" } & AcpPromptImage)> = [
      { type: "text", text: this.opts.provider.legacy ? text : this.opts.systemPrompt + "\n\n" + text },
    ];
    if (this.promptImageSupported) {
      for (const image of images) {
        promptBlocks.push({ type: "image", data: image.data, mimeType: image.mimeType });
      }
    }
    this.turnChunks = [];
    this.turnSteps = 0;
    this.turnSeenToolCalls.clear();
    this.turnHitLimit = false;
    this.nativeTools.clear();
    this.bridgeTools.clear();
    this.toolReturned = false;
    this.turnActive = true;
    try {
      await this.callPromptRpc({
        sessionId: this.sessionId,
        prompt: promptBlocks,
      });
    } catch (err) {
      if (classifyInferenceError(err) === "upstream_auth") {
        this.retireAuthStale(err instanceof Error ? err : new Error(String(err)));
      }
      throw err;
    } finally {
      this.turnActive = false;
    }
    const reply = this.turnChunks.join("");
    const banner = detectAcpErrorBanner(reply);
    if (banner) {
      const err = new Error((banner.kind === "auth" ? "ACP authentication error: " : "ACP provider error: ") + banner.message);
      if (banner.kind === "auth") this.retireAuthStale(err);
      throw err;
    }
    return { text: reply, hitStepLimit: this.turnHitLimit };
  }

  async abort(): Promise<void> {
    if (!this.sessionLive) return;
    try {
      this.shared.notify("session/cancel", { sessionId: this.sessionId });
    } catch {
      // Ignore cancel write errors when shutting down.
    }
  }

  private retireWedged(): void {
    const shared = this.shared;
    if (!shared.running) return;
    const epoch = shared.epoch;
    this.wedgedEpoch = epoch;
    // 共享常驻进程模式下仅解绑本会话，不定时杀共享进程，避免把空闲同伴的会话记忆一起清掉。
    if (this.opts.processHost) {
      this.dropSession();
      this.forceNewSession = true;
      return;
    }
    setTimeout(() => {
      if (this.disposed || this.wedgedEpoch !== epoch || shared.epoch !== epoch || !shared.running) return;
      if (shared.otherBusy(this)) return;
      this.wedgedEpoch = undefined;
      shared.kill(new Error("ACP process wedged"));
    }, 1_000).unref();
  }

  // 只解绑本会话：正在跑的回合先发 session/cancel，共享进程和其他会话不受影响。
  dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    const shared = this.process;
    if (!shared) return;
    if (this.turnActive) void this.abort();
    this.activePromptFail?.(new Error("ACP session is disposed"));
    this.dropSession();
    shared.detach(this);
    this.opts.processHost?.release(this.opts.provider, this.scope, shared);
    this.promptImageSupported = false;
    if (this.ownHost) {
      untrackAcpProcessHost(this.ownHost);
      this.ownHost.closeAll();
    }
  }
}
