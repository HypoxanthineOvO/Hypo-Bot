import { useEffect, useRef, useState } from "react";
import { useNames } from "../names";
import type { JournalEntry } from "../types";
import { OUTCOME, pct, stripDecision, timeSec, type Station } from "../words";
import { judgeCompact, demoMark, demoWhy, QUESTION_SHORT, type Cell } from "./StepData";
import { describe } from "./StepDescribe";
import { foldTarget, isOmitted } from "./StepFold";

type Row = {
  key: string;
  entries: JournalEntry[]; // 合并显示的几条（辨事的几问合成一行）
  station: Station;
  times: number;
  last: string;
  ended?: boolean; // 会话在这一步之后处理完了这次派送
  recorded?: boolean; // 已记入发送记录
};

// 经过：按时间排好的每一步，摆出这一步的数据；同一站连续的几步在左侧共用一个站名
export function Steps({ journal, stations, highlight, showAll, place }: { journal: JournalEntry[]; stations: Station[]; highlight: Station | null; showAll: boolean; place?: string }) {
  const names = useNames();
  const [open, setOpen] = useState<Set<string>>(new Set());
  const box = useRef<HTMLDivElement>(null);

  const rows: Row[] = [];
  journal.forEach((j, i) => {
    const station = stations[i];
    if (showAll) {
      rows.push({ key: j.id, entries: [j], station, times: 1, last: j.at });
      return;
    }
    if (isOmitted(j)) return;
    const fold = foldTarget(j);
    if (fold === "end" && rows.length) {
      rows[rows.length - 1].ended = true;
      return;
    }
    if (fold === "recorded") {
      // 并到同一条发送申请的前一行（出口裁决或发送结果）
      const target = [...rows].reverse().find((x) => x.entries.some((e) => e.refs.snd_id && e.refs.snd_id === j.refs.snd_id));
      if (target) {
        target.recorded = true;
        return;
      }
    }
    const prev = rows[rows.length - 1];
    const p = prev?.entries[prev.entries.length - 1];
    // 同一次判断请求的几条记录 at 相同：合成一行，各问仍能分别点开
    if (p && j.action === "judge" && p.action === "judge" && p.module === j.module && p.at === j.at) {
      prev.entries.push(j);
      return;
    }
    // 相邻且相同的其他重试合成一行，写明次数
    if (p && j.action !== "judge" && prev.entries.length === 1 && p.module === j.module && p.summary === j.summary && p.outcome === j.outcome) {
      prev.times += 1;
      prev.last = j.at;
      return;
    }
    rows.push({ key: j.id, entries: [j], station, times: 1, last: j.at });
  });

  useEffect(() => {
    if (!highlight || !box.current) return;
    box.current.querySelector(".step.hl")?.scrollIntoView({ block: "center", behavior: "smooth" });
  }, [highlight]);

  if (!rows.length) return <p className="muted">还没有记录</p>;
  return (
    <div className="steps" ref={box}>
      {rows.map((r, k) => {
        const j = r.entries[0];
        const first = k === 0 || rows[k - 1].station !== r.station;
        const repeat = !first && rows[k - 1].entries[0].module === j.module;
        const views = r.entries.map((e) => describe(e, e.outcome === "blocked" ? stripDecision(e.summary) : e.summary, names, { place }));
        const isJudge = j.action === "judge" && (j.detail as { kind?: string }).kind === "judge";
        const judgeFailed = isJudge && r.entries.every((e) => e.outcome === "failed" || !(e.detail as { choice?: string }).choice);
        let cells: Cell[];
        if (judgeFailed) {
          const nth = rows.slice(0, k + 1).filter((x) => x.entries[0].module === j.module && x.entries[0].action === "judge" && x.entries.every((e) => e.outcome === "failed")).length;
          const e0 = r.entries.find((e) => (e.detail as { error?: { message?: string } }).error?.message);
          const why = (e0?.detail as { error?: { message?: string } } | undefined)?.error?.message ?? "";
          cells = [{ value: "这次判断请求没有完成", tone: "bad" }, { value: `第 ${nth} 次`, tone: "muted" }, ...(why ? [{ value: why, tone: "muted" as const }] : [])];
        } else if (isJudge && r.entries.length > 1) {
          cells = r.entries.map((e) => e.outcome === "skipped"
            ? { value: e.summary, tone: "muted" }
            : judgeCompact(e.detail as Record<string, unknown>, names));
        } else cells = views.flatMap((v) => v.cells);
        const demo = views.find((v) => v.demo)?.demo;
        const expandable = views.some((v) => v.body);
        const isOpen = open.has(r.key);
        const toggle = () => setOpen((s) => {
          const n = new Set(s);
          if (n.has(r.key)) n.delete(r.key);
          else n.add(r.key);
          return n;
        });
        const conf = j.confidence != null && r.entries.length === 1 && !cells.some((c) => c.value.includes(pct(j.confidence))) ? j.confidence : null;
        return (
          <div key={r.key} className={`step o-${j.outcome}${first ? " first" : ""}${repeat ? " repeat" : ""}${highlight === r.station ? " hl" : ""}${isOpen ? " open" : ""}`}>
            <span className="step-station">{first ? r.station : ""}</span>
            <span className="step-time" title={r.times > 1 ? `最后一次 ${timeSec(r.last)}` : undefined}>{timeSec(j.at)}</span>
            <span className="step-mod">
              <span className="step-name">{names.module(j.module) || names.node(j.module)}</span>
              <span className="step-sub">{names.moduleSub(j.module)}</span>
            </span>
            <button className="step-data" onClick={expandable ? toggle : undefined} disabled={!expandable} aria-expanded={expandable ? isOpen : undefined}>
              {cells.map((c, n) => (
                <span key={n} className={`cell${c.tone ? ` t-${c.tone}` : ""}`}>
                  {n > 0 && <span className="cell-sep" aria-hidden="true">｜</span>}
                  {c.label && <span className="cell-label">{c.label} </span>}
                  {c.value}
                </span>
              ))}
              {demo && <span className="demo">{demo}</span>}
              {r.recorded && <span className="cell-tail">已记入发送记录</span>}
              {r.ended && <span className="cell-tail" title="会话处理完这次派送">处理完</span>}
            </button>
            <span className="step-right">
              {conf != null && <span className="step-conf">把握 {pct(conf)}</span>}
              {j.duration_ms >= 1000 && <span className="step-dur">用时 {j.duration_ms >= 10000 ? Math.round(j.duration_ms / 1000) : (j.duration_ms / 1000).toFixed(1)} 秒</span>}
              {j.outcome !== "ok" && !judgeFailed && (j.detail as { kind?: string }).kind !== "gate" && <span className="step-out">{OUTCOME[j.outcome]}{r.times > 1 ? ` ${r.times} 次` : ""}</span>}
              {expandable && <span className="step-caret" aria-hidden="true">{isOpen ? "▾" : "▸"}</span>}
            </span>
            {isOpen && (
              <div className="step-body">
                {(() => {
                  const demoEntry = r.entries.find((e) => demoMark(e.detail));
                  return demoEntry ? <div className="demo-note">{demoWhy(demoEntry.detail as Record<string, unknown>)}</div> : null;
                })()}
                {r.entries.map((e, n) => (
                  <div key={e.id} className="step-block">
                    {r.entries.length > 1 && <div className="step-block-title">{QUESTION_SHORT[(e.detail as { question_id?: string }).question_id ?? ""] ?? e.summary}</div>}
                    {views[n].body}
                  </div>
                ))}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}

