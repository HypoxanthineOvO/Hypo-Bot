import { useState } from "react";
import { api } from "../api";
import { useLive, useLoad, useNav, useReset } from "../hooks";
import { Notice, Section, Skeleton } from "../components/Bits";
import type { ReportDetail, ReportMeta } from "../types";
import { timeShort } from "../words";

const STATUS_LABEL: Record<string, string> = {
  done: "已完成",
  waiting_owner: "等待拍板",
  approved: "已同意（执行中）",
  executed: "已批准并执行完成",
  rejected: "已拒绝",
  failed: "执行失败",
  timed_out: "已超时中止",
};

export function ReportsView() {
  const { route, go } = useNav();
  const data = useLoad(() => api.reports(), []);
  useLive(() => data.reload());
  useReset(() => data.reload());

  const [selectedPath, setSelectedPath] = useState<string | null>(() => route.params.get("path"));
  const [detail, setDetail] = useState<ReportDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState("");

  const openReport = async (relPath: string) => {
    setSelectedPath(relPath);
    setDetailLoading(true);
    setDetailError("");
    try {
      const loaded = await api.report(relPath);
      setDetail(loaded);
    } catch (e) {
      setDetailError(e instanceof Error ? e.message : "无法读取报告");
      setDetail(null);
    } finally {
      setDetailLoading(false);
    }
  };

  const items = data.data?.items ?? [];
  const byDate = new Map<string, ReportMeta[]>();
  for (const it of items) {
    const day = it.date || "未分类日期";
    byDate.set(day, [...(byDate.get(day) ?? []), it]);
  }

  return (
    <div className="page">
      <div className="page-head">
        <h2 className="page-title">排查与分析报告</h2>
        <span className="page-sub">按天归档（YYYY/MM/DD/*.md）· 共 {items.length} 份</span>
      </div>

      {data.error && !data.data ? (
        <Notice tone="bad" text={data.error} action="重试" onAction={data.reload} />
      ) : !data.data ? (
        <Skeleton rows={3} />
      ) : items.length === 0 ? (
        <Notice text="暂无后台排查或分析报告" />
      ) : (
        [...byDate.entries()].map(([day, list]) => (
          <Section key={day} title={day} extra={`${list.length} 份`}>
            <ul className="digest-items">
              {list.map((it) => (
                <li key={it.rel_path} className="digest-item">
                  <p className="digest-text">
                    <strong>{it.title}</strong> · {STATUS_LABEL[it.status] ?? it.status}
                    {it.machine ? ` · ${it.machine}` : ""}
                    {it.model ? ` · ${it.model}` : ""}
                    {it.report_model ? ` → ${it.report_model}` : ""}
                  </p>
                  {it.summary && <p className="digest-text">{it.summary}</p>}
                  <div className="digest-meta">
                    <span>{it.rel_path}</span>
                    {it.created_at && <span>{timeShort(it.created_at)}</span>}
                    <button className="link" onClick={() => openReport(it.rel_path)}>
                      {selectedPath === it.rel_path ? "刷新正文" : "阅读全文"}
                    </button>
                    {it.ask_id && (
                      <button className="link" onClick={() => go("asks")}>查看请示</button>
                    )}
                    {it.trace_id && (
                      <button className="link" onClick={() => go("traces", { bat: it.trace_id ?? undefined })}>查看追踪</button>
                    )}
                  </div>
                </li>
              ))}
            </ul>
          </Section>
        ))
      )}

      {selectedPath && (
        <Section title={detail?.title ?? selectedPath} extra={selectedPath}>
          {detailLoading ? (
            <Skeleton rows={4} />
          ) : detailError ? (
            <Notice tone="bad" text={detailError} action="重试" onAction={() => openReport(selectedPath)} />
          ) : detail ? (
            <pre style={{ whiteSpace: "pre-wrap", wordBreak: "break-word", lineHeight: 1.6, margin: 0, fontFamily: "inherit" }}>
              {detail.markdown}
            </pre>
          ) : null}
        </Section>
      )}
    </div>
  );
}
