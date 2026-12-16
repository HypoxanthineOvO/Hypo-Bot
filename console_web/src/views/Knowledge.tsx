import { useState } from "react";
import { api } from "../api";
import { useLive, useLoad, useNav, useReset } from "../hooks";
import { Notice, Section, Skeleton } from "../components/Bits";
import type { KnowledgeEntry } from "../types";
import { timeShort } from "../words";

const CATEGORY: Record<string, string> = {
  decision: "决定", resource: "资源", note: "备注",
  model: "服务器型号", fault: "故障", after_sales: "售后进展", contact: "联系人", progress: "进度", todo: "待办",
};
const STATUS: Record<string, string> = { unconfirmed: "未确认", confirmed: "已确认", rejected: "已驳回" };

export function KnowledgeView() {
  const data = useLoad(() => api.knowledge(), []);
  useLive(() => data.reload());
  useReset(() => data.reload());
  const items = data.data?.items ?? [];
  const places = new Map<string, KnowledgeEntry[]>();
  for (const it of items) places.set(it.place_title || it.place_key, [...(places.get(it.place_title || it.place_key) ?? []), it]);
  const c = data.data?.counts ?? {};
  return (
    <div className="page">
      <div className="page-head">
        <h2 className="page-title">群知识</h2>
        {data.data && (
          <span className="page-sub">
            {data.data.enabled ? "每天整理一次" : "已关闭"} · 未确认 {c.unconfirmed ?? 0} · 已确认 {c.confirmed ?? 0} · 已驳回 {c.rejected ?? 0} · 只整理，不发消息
          </span>
        )}
      </div>
      {data.error && !data.data ? (
        <Notice tone="bad" text={data.error} action="重试" onAction={data.reload} />
      ) : !data.data ? (
        <Skeleton rows={3} />
      ) : items.length === 0 ? (
        <Notice text="还没有整理出群知识" />
      ) : (
        [...places.entries()].map(([title, list]) => (
          <Section key={title} title={title} extra={`${list.length} 条`}>
            <ul className="digest-items">
              {list.map((it) => <Row key={it.id} it={it} onChanged={data.reload} />)}
            </ul>
          </Section>
        ))
      )}
    </div>
  );
}

function Row({ it, onChanged }: { it: KnowledgeEntry; onChanged: () => void }) {
  const { go } = useNav();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const decide = async (d: "confirm" | "reject") => {
    setBusy(true);
    setError("");
    try {
      await api.decideKnowledge(it.id, d);
      onChanged();
    } catch (e) {
      setError(e instanceof Error ? e.message : "没有成功");
    } finally {
      setBusy(false);
    }
  };
  const last = it.evidence[it.evidence.length - 1];
  return (
    <li className="digest-item">
      <p className="digest-text">
        <strong>{CATEGORY[it.category] ?? it.category}</strong> · {it.title}（{STATUS[it.status] ?? it.status}
        {it.updated_since_decision ? "，之后有新消息" : ""}）
      </p>
      {it.evidence.slice(-3).map((e) => (
        <p key={e.evt_id} className="digest-text">{timeShort(e.at)} {e.speaker}：{e.quote}</p>
      ))}
      <div className="digest-meta">
        <span>{it.evidence.length} 条来源</span>
        {last?.bat_id && <button className="link" onClick={() => go("traces", { bat: last.bat_id ?? undefined })}>看最近一条</button>}
        {it.status !== "confirmed" && <button className="link" disabled={busy} onClick={() => decide("confirm")}>确认</button>}
        {it.status !== "rejected" && <button className="link" disabled={busy} onClick={() => decide("reject")}>驳回</button>}
        {error && <span>{error}</span>}
      </div>
    </li>
  );
}
