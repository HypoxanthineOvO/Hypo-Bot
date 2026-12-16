import type {
  AsksResponse, DigestResponse, FollowUpsResponse, KnowledgeResponse, KnowledgeEntry, FacetsResponse, OverviewResponse, Presets,
  TraceResponse, TracesResponse, Ask, JournalEntry, Architecture, ReportsResponse, ReportDetail,
} from "./types";
import { normalizeArchitecture } from "./archModel";

export class RequestError extends Error {
  constructor(message: string, public status: number) {
    super(message);
  }
}

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(url, {
      ...init,
      headers: { "Content-Type": "application/json", ...(init?.headers ?? {}) },
    });
  } catch {
    throw new RequestError("连不上页面服务", 0);
  }
  if (!res.ok) {
    let message = "";
    try {
      const body = await res.json();
      message = typeof body?.message === "string" ? body.message : "";
    } catch {
      /* 非 JSON 响应 */
    }
    if (!message) {
      if (res.status === 502 || res.status === 503 || res.status === 504 || res.status === 500)
        message = url.startsWith("/api/sim") ? "连不上模拟渠道" : "连不上核心服务";
      else if (res.status === 404) message = "没有找到这条记录";
      else message = `请求没有成功（${res.status}）`;
    }
    throw new RequestError(message, res.status);
  }
  return (await res.json()) as T;
}

const core = (path: string) => `/api/core/v1/console${path}`;

export type TraceQuery = { module?: string; category?: string; node?: string; person?: string; result?: string };

export const api = {
  traces(q: TraceQuery & { before?: string; limit?: number }, signal?: AbortSignal) {
    const p = new URLSearchParams();
    for (const [k, v] of Object.entries(q)) if (v !== undefined && v !== "") p.set(k, String(v));
    return request<TracesResponse>(core(`/traces?${p}`), { signal });
  },
  trace: (id: string, signal?: AbortSignal) => request<TraceResponse>(core(`/traces/${encodeURIComponent(id)}`), { signal }),
  facets: () => request<FacetsResponse>(core("/facets")),
  overview: () => request<OverviewResponse>(core("/overview")),
  architecture: async () => normalizeArchitecture(await request<unknown>(core("/architecture"))),
  asks: (status?: string) => request<AsksResponse>(core(`/asks${status ? `?status=${status}` : ""}`)),
  digest: () => request<DigestResponse>(core("/digest")),
  followups: () => request<FollowUpsResponse>(core("/followups")),
  knowledge: () => request<KnowledgeResponse>(core("/knowledge")),
  decideKnowledge: (id: string, decision: "confirm" | "reject") =>
    request<{ item: KnowledgeEntry }>(core(`/knowledge/${encodeURIComponent(id)}/${decision}`), { method: "POST" }),
  reports: (date?: string) => request<ReportsResponse>(core(`/reports${date ? `?date=${encodeURIComponent(date)}` : ""}`)),
  report: (relPath: string) => request<ReportDetail>(core(`/reports/${relPath.split("/").map(encodeURIComponent).join("/")}`)),
  say: (text: string) =>
    request<{ evt_id: string; bat_id: string }>(core("/say"), { method: "POST", body: JSON.stringify({ text }) }),
  answer: (askId: string, choice: string, note?: string) =>
    request<{ ask: Ask }>(core(`/asks/${encodeURIComponent(askId)}/answer`), {
      method: "POST",
      body: JSON.stringify(note ? { choice, note } : { choice }),
    }),
  simChannels: () => request<{ channels: string[] }>("/api/sim-channels"),
  presets: (channel: string) => request<Presets>(`/api/sim/${channel}/v1/simulate/presets`),
  simulate: (channel: string, body: unknown) =>
    request<{ accepted: string[] }>(`/api/sim/${channel}/v1/simulate`, { method: "POST", body: JSON.stringify(body) }),
};

export type StreamState = "connecting" | "open" | "down";

// 实时流：断开后自动重连，带上次读到的位置续读。
// 带位置的重连失败时（例如核心换了数据，不认识这个位置），下一次不带位置重连，
// 连上后通知页面把数据整体重新取一遍；不带位置也连不上，才算真的断开。
// 连接空闲一段时间后主动换一条：核心停机时旧连接可能一直挂着不报错，换连接才能发现核心已经换了。
const IDLE_RECYCLE_MS = 45000;
export function openStream(
  onEntry: (e: JournalEntry) => void,
  onState: (s: StreamState) => void,
  onReset: () => void,
) {
  let source: EventSource | null = null;
  let closed = false;
  let timer: number | undefined;
  let lastId: string | undefined;
  let failures = 0;
  let resetPending = false;
  let lastActivity = Date.now();
  let isOpen = false;

  const connect = () => {
    if (closed) return;
    onState(failures ? "down" : "connecting");
    const url = core(`/stream?after=${encodeURIComponent(lastId ?? "latest")}`);
    source = new EventSource(url);
    source.onopen = () => {
      failures = 0;
      isOpen = true;
      lastActivity = Date.now();
      onState("open");
      if (resetPending) {
        resetPending = false;
        onReset();
      }
    };
    source.addEventListener("journal", (ev) => {
      const msg = ev as MessageEvent;
      lastId = msg.lastEventId || lastId;
      lastActivity = Date.now();
      try {
        onEntry(JSON.parse(msg.data));
      } catch {
        /* 忽略坏数据 */
      }
    });
    source.onerror = () => {
      isOpen = false;
      source?.close();
      if (lastId) {
        // 先丢掉续读位置马上再试一次，不急着报断开
        lastId = undefined;
        resetPending = true;
        timer = window.setTimeout(connect, 500);
        return;
      }
      failures += 1;
      onState("down");
      timer = window.setTimeout(connect, Math.min(10000, 1000 * failures));
    };
  };
  connect();
  const watchdog = window.setInterval(() => {
    if (closed || !isOpen || Date.now() - lastActivity < IDLE_RECYCLE_MS) return;
    isOpen = false;
    source?.close();
    window.clearTimeout(timer);
    connect();
  }, 5000);
  return {
    close() {
      closed = true;
      window.clearInterval(watchdog);
      window.clearTimeout(timer);
      source?.close();
    },
    reconnect() {
      window.clearTimeout(timer);
      source?.close();
      connect();
    },
  };
}
