import type { BatchResult, JournalEntry, TraceResponse } from "../types";
import { STATIONS, type Station } from "../words";
import { foldTarget, isOmitted } from "./StepFold";

type StopKind = "passed" | "stopped" | "blocked" | "failed" | "notReached" | "skipped";
export type RouteStop = { station: Station; kind: StopKind; text: string; tone?: BatchResult };

// 停点只靠站位和那一句短文字表示，圆点不另换形状、不着色
const MARK: Record<StopKind, string> = {
  passed: "●",
  stopped: "●",
  blocked: "●",
  failed: "●",
  notReached: "○",
  skipped: "—",
};

// 根据逐条记录和这批的结果，算出五站各自的情况
export function computeRoute(
  t: TraceResponse,
  journal: JournalEntry[],
  stations: Station[],
  result: BatchResult,
  moduleName: (id: string) => string,
): RouteStop[] {
  // 路线追踪这批要对外发的主申请；同一批里另有发给你本人的通知（如请示通知）时，那条不算进路线
  const outward = t.sends.filter((s) => !("owner_tier" in s.target));
  const noticeIds = new Set(outward.length ? t.sends.filter((s) => "owner_tier" in s.target).map((s) => s.id) : []);
  const isNotice = (j: JournalEntry) => !!j.refs.snd_id && noticeIds.has(j.refs.snd_id);
  // 每站的步数与经过区默认显示的行数一致：省略、并入的记录不计，同一次判断请求的几问算一步
  const count = new Map<Station, number>();
  journal.forEach((j, i) => {
    if (isOmitted(j) || foldTarget(j) || isNotice(j)) return;
    const p = journal[i - 1];
    if (p && j.action === "judge" && p.action === "judge" && p.module === j.module && p.at === j.at) return;
    count.set(stations[i], (count.get(stations[i]) ?? 0) + 1);
  });
  const lastIdx = (pred: (j: JournalEntry) => boolean) => {
    for (let i = journal.length - 1; i >= 0; i--) if (!isNotice(journal[i]) && pred(journal[i])) return i;
    return -1;
  };
  // 停在哪一站、怎么停的
  let stopAt: Station | null = null;
  let stop: Omit<RouteStop, "station"> | null = null;
  if (result === "blocked") {
    const i = lastIdx((j) => j.outcome === "blocked");
    if (i >= 0) {
      stopAt = stations[i];
      stop = { kind: "blocked", text: `被${moduleName(journal[i].module) || "出口"}拦下`, tone: "blocked" };
    }
  } else if (result === "failed") {
    const i = lastIdx((j) => j.outcome === "failed");
    if (i >= 0) {
      stopAt = stations[i];
      stop = { kind: "failed", text: `${moduleName(journal[i].module)}失败`, tone: "failed" };
    }
  } else if (result === "waiting_judge") {
    // 失败的是判断那一步，标在它所在的站上
    const i = lastIdx((j) => j.action === "judge" && j.outcome === "failed");
    stopAt = i >= 0 ? stations[i] : "总机";
    stop = { kind: "failed", text: `${i >= 0 ? moduleName(journal[i].module) : "判断"}没有完成`, tone: "waiting_judge" };
  } else if (result === "waiting_ask") {
    const ask = t.asks.find((a) => a.status === "open");
    const i = lastIdx((j) => j.action === "ask" || j.outcome === "blocked");
    stopAt = i >= 0 ? stations[i] : "出口";
    stop = { kind: "stopped", text: ask ? `等你答复 #${ask.code}` : "等你答复", tone: "waiting_ask" };
  } else if (result === "deferred") {
    stopAt = "出口";
    stop = { kind: "stopped", text: "留到晚间", tone: "deferred" };
  } else if (result === "in_progress") {
    const i = journal.length - 1;
    stopAt = i >= 0 ? stations[i] : "收发室";
    stop = { kind: "stopped", text: i >= 0 ? `停在${moduleName(journal[i].module)}` : "等待处理", tone: "in_progress" };
  }
  const reached = stopAt ? STATIONS.indexOf(stopAt) : Math.max(...STATIONS.map((s, k) => (count.get(s) ? k : -1)));
  return STATIONS.map((station, k) => {
    const n = count.get(station) ?? 0;
    if (station === stopAt && stop) return { station, ...stop };
    if (k > reached) return { station, kind: "notReached", text: "没走到" };
    if (!n) return { station, kind: "skipped", text: "不经过" };
    return { station, kind: "passed", text: `${n} 步` };
  });
}

// 同一批里已经发给你本人的通知（不算进路线），在路线下另写一句
export function noticeLine(t: TraceResponse): string {
  const outward = t.sends.filter((s) => !("owner_tier" in s.target));
  if (!outward.length) return "";
  const n = t.sends.filter((s) => "owner_tier" in s.target && s.status === "sent");
  return n.length ? "已通知你本人" : "";
}

export function Route({ stops, active, onPick }: { stops: RouteStop[]; active: Station | null; onPick: (s: Station | null) => void }) {
  const last = stops.reduce((m, s, i) => (s.kind !== "notReached" ? i : m), 0);
  return (
    <ol className="route" aria-label="这一批走到了哪儿">
      {stops.map((s, i) => (
        <li key={s.station} className={`stop s-${s.kind}${s.tone ? ` r-${s.tone}` : ""}${i < last ? " done" : ""}`}>
          <button
            className={`stop-btn${active === s.station ? " on" : ""}`}
            disabled={s.kind === "notReached" || s.kind === "skipped"}
            onClick={() => onPick(active === s.station ? null : s.station)}
            aria-pressed={active === s.station}
            title={s.kind === "notReached" || s.kind === "skipped" ? undefined : "在下面的经过里标出这一站的步骤"}
          >
            <span className="stop-name">{s.station}</span>
            <span className="stop-mark" aria-hidden="true">{MARK[s.kind]}</span>
            <span className="stop-text">{s.text}</span>
          </button>
        </li>
      ))}
    </ol>
  );
}
