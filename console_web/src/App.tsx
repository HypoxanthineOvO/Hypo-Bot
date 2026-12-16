import { useEffect, useMemo, useRef, useState } from "react";
import { api, openStream, type StreamState } from "./api";
import { LiveBus, LiveContext, RouteContext, useLoad, useRoute } from "./hooks";
import { makeNames, NamesContext } from "./names";
import { TracesView } from "./views/Traces";
import { AsksView } from "./views/Asks";
import { DigestView } from "./views/Digest";
import { FollowUpsView } from "./views/FollowUps";
import { KnowledgeView } from "./views/Knowledge";
import { ReportsView } from "./views/Reports";
import { ArchitectureView } from "./views/Architecture";

export function App() {
  const [route, go] = useRoute();
  const bus = useMemo(() => new LiveBus(), []);
  const [stream, setStream] = useState<StreamState>("connecting");
  const streamRef = useRef<ReturnType<typeof openStream> | null>(null);

  const facets = useLoad(() => api.facets(), []);
  const overview = useLoad(() => api.overview(), []);
  const openAsks = useLoad(() => api.asks("open"), []);
  const digest = useLoad(() => api.digest(), []);
  const arch = useLoad(() => api.architecture(), []);
  useEffect(() => {
    const s = openStream((e) => bus.push(e), setStream, () => bus.reset());
    streamRef.current = s;
    return () => s.close();
  }, [bus]);

  useEffect(() => {
    let reloadTimer: number | undefined;
    let needFacets = false;
    const flush = () => {
      reloadTimer = undefined;
      overview.reload();
      arch.reload();
      openAsks.reload();
      digest.reload();
      if (needFacets) {
        needFacets = false;
        facets.reload();
      }
    };
    const offSub = bus.subscribe((entries) => {
      if (entries.some((e) => e.action === "config_change" || e.trace_id === "system")) needFacets = true;
      if (reloadTimer === undefined) {
        reloadTimer = window.setTimeout(flush, 1000);
      }
    });
    const offReset = bus.onReset(() => {
      if (reloadTimer !== undefined) {
        window.clearTimeout(reloadTimer);
        reloadTimer = undefined;
      }
      needFacets = false;
      facets.reload();
      overview.reload();
      arch.reload();
      openAsks.reload();
      digest.reload();
    });
    return () => {
      if (reloadTimer !== undefined) window.clearTimeout(reloadTimer);
      offSub();
      offReset();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [bus]);

  const names = useMemo(() => makeNames(facets.data, overview.data, arch.data), [facets.data, overview.data, arch.data]);

  const ov = overview.data;
  const problems: string[] = [];
  if (ov) {
    const b2 = ov.modules.find((m) => m.id === "B2");
    if (ov.judge && !ov.judge.ok && !(b2 && !b2.ok && b2.detail)) problems.push(ov.judge.detail.startsWith(ov.judge.name) ? ov.judge.detail : `${ov.judge.name}：${ov.judge.detail}`);
    for (const m of ov.modules) {
      if (m.ok) continue;
      if (m.detail) problems.push(/^[A-Z]\d$/.test(m.id) ? `${names.moduleLabel(m.id) || m.name}：${m.detail}` : m.detail);
      else if (/^[A-Z]\d$/.test(m.id)) problems.push(`${names.moduleLabel(m.id) || m.name}最近一次处理失败`);
      else {
        const last = [...ov.system_journal].reverse().find((j) => j.module === m.id && j.outcome === "failed");
        problems.push(last ? last.summary : `${m.name}最近一次处理失败`);
      }
    }
    for (const a of ov.adapters) if (!a.ok) problems.push(a.detail.startsWith(a.name) ? a.detail : `${a.name}：${a.detail}`);
    if (!ov.runtime.ok) problems.push(`${ov.runtime.name}：${ov.runtime.detail}`);
  }
  const coreDown = !!(facets.error && overview.error);
  const askCount = openAsks.data?.items.length ?? 0;
  const digestCount = digest.data?.items.length ?? 0;

  const tabs: { id: typeof route.view; label: string; badge?: string; alert?: boolean }[] = [
    { id: "arch", label: "架构", badge: problems.length ? "异常" : undefined, alert: problems.length > 0 },
    { id: "traces", label: "日志" },
    { id: "asks", label: "请示", badge: askCount ? String(askCount) : undefined },
    { id: "reports", label: "报告" },
    { id: "digest", label: "晚间汇总", badge: digestCount ? String(digestCount) : undefined },
    { id: "followups", label: "没回就催" },
    { id: "knowledge", label: "群知识" },
  ];

  return (
    <RouteContext.Provider value={{ route, go }}>
      <LiveContext.Provider value={bus}>
        <NamesContext.Provider value={names}>
          <div className="app">
            <header className="topbar">
              <div className="brand">助手控制台</div>
              <nav className="tabs" aria-label="视图">
                {tabs.map((t) => (
                  <button
                    key={t.id}
                    className={`tab${route.view === t.id ? " on" : ""}`}
                    aria-current={route.view === t.id ? "page" : undefined}
                    onClick={() => go(t.id)}
                  >
                    {t.label}
                    {t.badge && <span className={`count${t.alert ? " alert" : ""}`}>{t.badge}</span>}
                  </button>
                ))}
              </nav>
              <button className="btn primary" onClick={() => go("traces", { compose: "say" })}>
                发消息
              </button>
            </header>

            {coreDown ? (
              <div className="banner bad" role="alert">
                <span>{facets.error === "连不上核心服务" ? "连不上核心服务" : `连不上核心服务：${facets.error}`}</span>
                <button className="link" onClick={() => { facets.reload(); overview.reload(); openAsks.reload(); digest.reload(); }}>
                  重试
                </button>
              </div>
            ) : stream === "down" ? (
              <div className="banner warn" role="status">
                <span>实时更新已断开，正在重连</span>
                <button className="link" onClick={() => streamRef.current?.reconnect()}>立即重连</button>
              </div>
            ) : null}
            {!coreDown && problems.length > 0 && route.view !== "arch" && (
              <div className="banner bad" role="status">
                <span>{problems.join("；")}</span>
                <button className="link" onClick={() => go("arch")}>查看架构</button>
              </div>
            )}

            <main className="main">
              {route.view === "traces" && <TracesView facets={facets.data} />}
              {route.view === "asks" && <AsksView onChanged={() => { openAsks.reload(); digest.reload(); }} />}
              {route.view === "reports" && <ReportsView />}
              {route.view === "digest" && <DigestView />}
              {route.view === "followups" && <FollowUpsView />}
              {route.view === "knowledge" && <KnowledgeView />}
              {route.view === "arch" && <ArchitectureView arch={arch} overview={overview} />}
            </main>
          </div>
        </NamesContext.Provider>
      </LiveContext.Provider>
    </RouteContext.Provider>
  );
}
