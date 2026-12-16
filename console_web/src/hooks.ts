import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import type { JournalEntry } from "./types";
import { createReloadQueue } from "./reloadQueue";

// 通用的取数钩子：刷新时保留旧数据，不闪加载态
export function useLoad<T>(load: (signal: AbortSignal) => Promise<T>, deps: unknown[]) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const queue = useMemo(createReloadQueue, []);
  const active = useRef<typeof load | null>(null);
  const controller = useRef<AbortController | null>(null);
  // The caller supplies the values defining the request key.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const request = useCallback(load, deps);
  const reload = useCallback(() => {
    if (active.current !== request) return;
    void queue(async () => {
      if (active.current !== request) return;
      const abort = new AbortController();
      controller.current = abort;
      setLoading(true);
      try {
        const result = await request(abort.signal);
        if (active.current === request) {
          setData(result);
          setError(null);
        }
      } catch (error) {
        if (active.current === request) {
          setError(error instanceof Error ? error.message || "请求没有成功" : "请求没有成功");
        }
      } finally {
        controller.current = null;
        if (active.current === request) setLoading(false);
      }
    });
  }, [queue, request]);
  useEffect(() => {
    let mounted = true;
    active.current = request;
    setError(null);
    queueMicrotask(() => { if (mounted) reload(); });
    return () => {
      mounted = false;
      active.current = null;
      controller.current?.abort();
    };
  }, [request, reload]);
  return { data, error, loading, reload, setData };
}

// 实时流的分发：各视图订阅新流水账，自行决定刷新什么
type Listener = (entries: JournalEntry[]) => void;
export class LiveBus {
  private listeners = new Set<Listener>();
  private resetListeners = new Set<() => void>();
  // 后端数据整体换了：各视图丢掉缓存，重新取数
  onReset(fn: () => void) {
    this.resetListeners.add(fn);
    return () => void this.resetListeners.delete(fn);
  }
  reset() {
    this.pending = [];
    window.clearTimeout(this.timer);
    this.timer = undefined;
    this.resetListeners.forEach((fn) => fn());
  }
  private pending: JournalEntry[] = [];
  private timer: number | undefined;
  subscribe(fn: Listener) {
    this.listeners.add(fn);
    return () => void this.listeners.delete(fn);
  }
  push(e: JournalEntry) {
    this.pending.push(e);
    if (this.timer === undefined)
      this.timer = window.setTimeout(() => {
        const batch = this.pending;
        this.pending = [];
        this.timer = undefined;
        this.listeners.forEach((fn) => fn(batch));
      }, 350);
  }
}
export const LiveContext = createContext<LiveBus>(new LiveBus());

export function useReset(fn: () => void) {
  const bus = useContext(LiveContext);
  const ref = useRef(fn);
  ref.current = fn;
  useEffect(() => bus.onReset(() => ref.current()), [bus]);
}

export function useLive(fn: Listener) {
  const bus = useContext(LiveContext);
  const ref = useRef(fn);
  ref.current = fn;
  useEffect(() => bus.subscribe((b) => ref.current(b)), [bus]);
}

// 地址栏里的视图与参数
export type Route = { view: "arch" | "traces" | "asks" | "reports" | "digest" | "followups" | "knowledge"; params: URLSearchParams };
function parseHash(): Route {
  const raw = window.location.hash.replace(/^#\/?/, "");
  const [path, query] = raw.split("?");
  // 首页是架构；旧的“运行情况”地址也落到架构
  const view = (["arch", "traces", "asks", "reports", "digest", "followups", "knowledge"].includes(path) ? path : "arch") as Route["view"];
  return { view, params: new URLSearchParams(query ?? "") };
}
export function useRoute(): [Route, (view: Route["view"], params?: Record<string, string | undefined>) => void] {
  const [route, setRoute] = useState(parseHash);
  useEffect(() => {
    const on = () => setRoute(parseHash());
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  const go = useCallback((view: Route["view"], params?: Record<string, string | undefined>) => {
    const p = new URLSearchParams();
    for (const [k, v] of Object.entries(params ?? {})) if (v) p.set(k, v);
    const qs = p.toString();
    window.location.hash = `/${view}${qs ? `?${qs}` : ""}`;
  }, []);
  return [route, go];
}
export const RouteContext = createContext<{
  route: Route;
  go: (view: Route["view"], params?: Record<string, string | undefined>) => void;
}>({ route: { view: "arch", params: new URLSearchParams() }, go: () => {} });
export const useNav = () => useContext(RouteContext);
