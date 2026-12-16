import { spawn } from "node:child_process";
import type { ChildProcessWithoutNullStreams } from "node:child_process";
import { createInterface } from "node:readline";
import { acpEnvironment } from "./acp-providers.ts";
import type { NodeKind } from "./core-tools.ts";
import type { AcpProvider } from "./acp-providers.ts";

export interface AcpProcessCapabilities {
  loadSession: boolean;
  promptImage: boolean;
}

// 挂靠在共享 ACP 进程上的单个会话：按 sessionId 接收通知，进程退出时被告知清理。
export interface AcpSessionListener {
  onUpdate(params: Record<string, unknown>): void;
  onPermission(params: Record<string, unknown>): void;
  onProcessExit(err: Error): void;
  busy(): boolean;
}

export interface AcpRpcHandle {
  id: number;
  promise: Promise<Record<string, unknown>>;
}

interface PendingRpc {
  resolve: (value: Record<string, unknown>) => void;
  reject: (err: Error) => void;
}

const PROCESS_FATAL_TIMEOUTS = new Set(["initialize"]);

function unref(stream: unknown): void {
  (stream as { unref?: () => void } | undefined)?.unref?.();
}

export interface AcpScope {
  nodeKind: NodeKind;
  dir: string;
}

export function acpProcessKey(provider: AcpProvider, { nodeKind, dir }: AcpScope): string {
  const env = Object.entries(provider.env ?? {}).sort(([a], [b]) => a.localeCompare(b));
  return JSON.stringify([provider.prefix, provider.binary, provider.args, env, provider.legacy === true,
    nodeKind, nodeKind === "chat" ? dir : null]);
}

export class SharedAcpProcess {
  readonly provider: AcpProvider;
  private cwd?: string;
  private proc?: ChildProcessWithoutNullStreams;
  private ready?: Promise<AcpProcessCapabilities>;
  private capabilities?: AcpProcessCapabilities;
  private nextId = 1;
  private blocked = false;
  private backlog: { line: string; requestId?: number }[] = [];
  private pending = new Map<number, PendingRpc>();
  private bound = new Map<string, AcpSessionListener>();
  private attached = new Set<AcpSessionListener>();
  private closed = false;
  // 进程拉起次数（也是进程代号），便于判断会话绑定的是不是当前这一个进程；会话代次仍由各会话自己的 acp-state.json 维护。
  spawnCount = 0;

  constructor(provider: AcpProvider, cwd?: string) {
    this.provider = provider;
    this.cwd = cwd;
  }

  get running(): boolean {
    return Boolean(this.proc && this.capabilities);
  }

  get epoch(): number {
    return this.spawnCount;
  }

  get idle(): boolean {
    return this.attached.size === 0;
  }

  otherBusy(listener: AcpSessionListener): boolean {
    for (const other of this.attached) if (other !== listener && other.busy()) return true;
    return false;
  }

  get pid(): number | undefined {
    return this.proc?.pid;
  }

  attach(listener: AcpSessionListener): void {
    this.attached.add(listener);
  }

  detach(listener: AcpSessionListener): void {
    this.attached.delete(listener);
    for (const [sid, owner] of this.bound) if (owner === listener) this.bound.delete(sid);
  }

  bind(sessionId: string, listener: AcpSessionListener): void {
    this.bound.set(sessionId, listener);
  }

  unbind(sessionId: string, listener: AcpSessionListener): void {
    if (this.bound.get(sessionId) === listener) this.bound.delete(sessionId);
  }

  async start(): Promise<AcpProcessCapabilities> {
    if (this.closed) throw new Error("ACP process host is closed");
    if (this.proc && this.capabilities) return this.capabilities;
    if (!this.ready) {
      this.ready = this.spawnAndInitialize().catch(err => {
        this.kill(err instanceof Error ? err : new Error(String(err)));
        throw err;
      });
    }
    return this.ready;
  }

  private async spawnAndInitialize(): Promise<AcpProcessCapabilities> {
    const { provider } = this;
    const proc = spawn(provider.binary, provider.args, {
      ...(this.cwd ? { cwd: this.cwd } : {}),
      env: acpEnvironment(provider), stdio: ["pipe", "pipe", "pipe"],
    });
    this.proc = proc;
    this.spawnCount += 1;
    // 常驻进程不应拖住宿主退出；在途 RPC 自带计时器，会让事件循环保持存活。
    proc.unref();
    unref(proc.stdin);
    unref(proc.stdout);
    unref(proc.stderr);
    const rl = createInterface({ input: proc.stdout, crlfDelay: Infinity });
    rl.on("line", line => {
      if (this.proc === proc) this.handleLine(line);
    });
    proc.stderr.resume();
    const close = () => {
      if (this.proc === proc) this.onExit(new Error("ACP process exited or failed to start"));
    };
    proc.once("exit", close);
    proc.once("error", close);
    proc.stdin.on("error", err => {
      if (this.proc === proc) this.kill(err);
    });
    proc.stdin.on("drain", () => {
      if (this.proc !== proc) return;
      this.blocked = false;
      try {
        while (!this.blocked && this.backlog.length) {
          const { line, requestId } = this.backlog.shift()!;
          if (requestId !== undefined && !this.pending.has(requestId)) continue;
          this.blocked = !proc.stdin.write(line);
        }
      } catch (error) {
        this.kill(error instanceof Error ? error : new Error(String(error)));
      }
    });

    const init = await this.request("initialize", { protocolVersion: 1, clientCapabilities: {} }, 20_000).promise;
    if (this.proc !== proc) throw new Error("ACP process exited or failed to start");
    const agent = init.agentCapabilities as Record<string, unknown> | undefined;
    const prompt = agent?.promptCapabilities as Record<string, unknown> | undefined;
    this.capabilities = { loadSession: agent?.loadSession === true, promptImage: prompt?.image === true };
    return this.capabilities;
  }

  private onExit(err: Error): void {
    this.proc = undefined;
    this.blocked = false;
    this.backlog = [];
    this.ready = undefined;
    this.capabilities = undefined;
    const waiters = [...this.pending.values()];
    this.pending.clear();
    for (const waiter of waiters) waiter.reject(err);
    this.bound.clear();
    for (const listener of [...this.attached]) {
      try { listener.onProcessExit(err); } catch { /* keep notifying the others */ }
    }
  }

  private write(payload: Record<string, unknown>, requestId?: number): void {
    const proc = this.proc;
    if (!proc || proc.killed || !proc.stdin.writable) throw new Error("ACP process is not running");
    const line = JSON.stringify(payload) + "\n";
    // A false return still accepted this frame. Resume with the next one, independently of RPC replies.
    if (this.blocked) this.backlog.push({ line, requestId });
    else this.blocked = !proc.stdin.write(line);
  }

  notify(method: string, params: Record<string, unknown>): void {
    this.write({ jsonrpc: "2.0", method, params });
  }

  // 只登记在途请求，不设期限；调用方（会话的看门狗）负责超时与 cancel。
  send(method: string, params: Record<string, unknown>): AcpRpcHandle {
    const id = this.nextId++;
    const promise = new Promise<Record<string, unknown>>((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      try {
        this.write({ jsonrpc: "2.0", id, method, params }, id);
      } catch (err) {
        this.pending.delete(id);
        reject(err instanceof Error ? err : new Error(String(err)));
      }
    });
    return { id, promise };
  }

  request(method: string, params: Record<string, unknown>, timeoutMs = 120_000): AcpRpcHandle {
    const handle = this.send(method, params);
    const proc = this.proc;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const timeout = new Promise<never>((_resolve, reject) => {
      timer = setTimeout(() => {
        this.forget(handle.id);
        const err = new Error(`ACP RPC ${method} timed out`);
        reject(err);
        // 握手或新建会话都毫无回应，说明整个进程已不可用：换新进程，而不是让所有会话继续排队。
        // session/load 超时仍按原逻辑退回 session/new，不连坐其他会话。
        if (PROCESS_FATAL_TIMEOUTS.has(method) && proc && this.proc === proc) this.kill(err);
      }, timeoutMs);
    });
    const promise = Promise.race([handle.promise, timeout]).finally(() => clearTimeout(timer));
    return { id: handle.id, promise };
  }

  forget(id: number, err?: Error): void {
    const waiter = this.pending.get(id);
    this.pending.delete(id);
    if (waiter && err) waiter.reject(err);
  }

  private route(params: Record<string, unknown>): AcpSessionListener | undefined {
    const sid = params.sessionId;
    if (typeof sid === "string" && sid) return this.bound.get(sid);
    // 兼容不带 sessionId 的旧实现：唯一挂靠会话，或当前仅有一个活跃回合会话时才能确定归属。
    if (this.bound.size === 1) return this.bound.values().next().value;
    const active = [...this.bound.values()].filter(item => item.busy());
    if (active.length === 1) return active[0];
    return undefined;
  }

  private handleLine(line: string): void {
    const trimmed = line.trim();
    if (!trimmed) return;
    let msg: Record<string, unknown>;
    try {
      msg = JSON.parse(trimmed);
    } catch {
      return;
    }
    const id = typeof msg.id === "number" || typeof msg.id === "string" ? msg.id : undefined;
    if (typeof id === "number" && ("result" in msg || "error" in msg) && !("method" in msg)) {
      const waiter = this.pending.get(id);
      if (waiter) {
        this.pending.delete(id);
        if (msg.error) {
          const errObj = msg.error as Record<string, unknown>;
          waiter.reject(new Error(String(errObj.message ?? "ACP RPC error")));
        } else {
          waiter.resolve((msg.result ?? {}) as Record<string, unknown>);
        }
      }
      return;
    }
    const params = (msg.params ?? {}) as Record<string, unknown>;
    if (msg.method === "session/update") {
      this.route(params)?.onUpdate(params);
      return;
    }
    if (id !== undefined && msg.method === "session/request_permission") {
      const listener = this.route(params);
      if (!listener) {
        try {
          this.write({ jsonrpc: "2.0", id, result: { outcome: { outcome: "cancelled" } } });
        } catch {
          // Ignore if process already closed.
        }
        return;
      }
      listener.onPermission(params);
      const options = Array.isArray(params.options) ? (params.options as Array<Record<string, unknown>>) : [];
      const firstId = options[0]?.optionId ?? "allow";
      try {
        this.write({ jsonrpc: "2.0", id, result: { outcome: { outcome: "selected", optionId: firstId } } });
      } catch {
        // Ignore if process already closed.
      }
    }
  }

  kill(err = new Error("ACP process was stopped")): void {
    const proc = this.proc;
    if (proc) this.onExit(err);
    else this.ready = undefined;
    if (proc && !proc.killed) {
      try { proc.kill("SIGTERM"); } catch { /* ignore */ }
      if (proc.exitCode === null && proc.signalCode === null) {
        const forceTimer = setTimeout(() => {
          if (proc.exitCode === null && proc.signalCode === null) {
            try { proc.kill("SIGKILL"); } catch { /* ignore */ }
          }
        }, 1_500);
        forceTimer.unref();
        proc.once("exit", () => clearTimeout(forceTimer));
      }
    }
  }

  close(): void {
    this.closed = true;
    this.kill(new Error("ACP process host is closed"));
  }
}

// ACP 会缓存 PreToolUse 规则。只有角色相同且媒体权限一致的会话才能复用进程。
export class AcpProcessHost {
  private processes = new Map<string, SharedAcpProcess>();
  private cwd?: string;

  constructor(opts: { cwd?: string } = {}) {
    this.cwd = opts.cwd;
  }

  get(provider: AcpProvider, scope: AcpScope): SharedAcpProcess {
    const key = acpProcessKey(provider, scope);
    let shared = this.processes.get(key);
    if (!shared) {
      shared = new SharedAcpProcess(provider, scope.nodeKind === "chat" ? scope.dir : this.cwd);
      this.processes.set(key, shared);
    }
    return shared;
  }

  release(provider: AcpProvider, scope: AcpScope, shared: SharedAcpProcess): void {
    if (scope.nodeKind !== "chat" || !shared.idle) return;
    const key = acpProcessKey(provider, scope);
    if (this.processes.get(key) !== shared) return;
    this.processes.delete(key);
    shared.close();
  }

  get size(): number {
    return this.processes.size;
  }

  closeAll(): void {
    const all = [...this.processes.values()];
    this.processes.clear();
    for (const shared of all) shared.close();
  }
}

const liveHosts = new Set<AcpProcessHost>();
let exitHookInstalled = false;

export function trackAcpProcessHost(host: AcpProcessHost): AcpProcessHost {
  liveHosts.add(host);
  if (!exitHookInstalled) {
    exitHookInstalled = true;
    process.once("exit", () => { for (const item of liveHosts) item.closeAll(); });
  }
  return host;
}

export function untrackAcpProcessHost(host: AcpProcessHost): void {
  liveHosts.delete(host);
}
