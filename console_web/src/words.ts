// 所有状态和动作的中文说法集中在这里，页面上不出现英文枚举词。
import type { BatchResult, JournalEntry, TraceResponse } from "./types";

export const RESULT_WORD: Record<BatchResult, string> = {
  failed: "失败",
  blocked: "被拦下",
  waiting_ask: "等你答复",
  waiting_judge: "等待判断",
  in_progress: "处理中",
  deferred: "留到晚间",
  dry_run: "演习未发",
  sent: "已发出",
  record_only: "只记录",
};
export const RESULT_ORDER: BatchResult[] = [
  "failed", "blocked", "waiting_ask", "waiting_judge", "in_progress",
  "deferred", "dry_run", "sent", "record_only",
];

export const BATCH_STATUS: Record<string, string> = {
  open: "攒消息中", closed: "待处理", waiting_judge: "等待判断",
  routed: "已分派", done: "已完成", failed: "失败",
};
export const ROUTE_ACTION: Record<string, string> = {
  direct: "直达", director: "交主任", record_only: "只记录", hold: "暂缓",
};
export const SEND_STATUS: Record<string, string> = {
  received: "已提交", relayed: "转给发言人", blocked: "被拦下", waiting_ask: "等你答复",
  deferred: "留到晚间", approved: "已放行", sending: "发送中", sent: "已发出",
  failed: "发送失败", unknown: "结果不明", dry_run: "演习未发",
};
export const SEND_KIND: Record<string, string> = { say: "消息", file: "文件", notify_owner: "通知" };
export const DECISION: Record<string, string> = {
  allow: "放行", block: "拦下", ask_owner: "请示你", defer: "留到晚间",
};
export const DECIDED_BY: Record<string, string> = { rules: "按规则", owner: "你决定" };
export const ASK_STATUS: Record<string, string> = { open: "等你答复", answered: "已答复", expired: "已过期" };
export const URGENCY: Record<string, string> = { now: "现在就问", nightly: "晚间一起问" };
export const CAP_STATUS: Record<string, string> = {
  received: "已提交", waiting_ask: "等你同意", running: "执行中", ok: "完成",
  failed: "失败", denied: "被拒绝", unknown: "结果不明",
};
export const DELIVERY_STATUS: Record<string, string> = {
  queued: "排队中", submitted: "处理中", finished: "完成", failed: "失败", cancelled: "已取消",
};
export const DELIVERY_EXPECT: Record<string, string> = { reply: "答复", relay: "转述", task: "办任务", note: "知会" };
export const TASK_STATUS: Record<string, string> = {
  running: "进行中", waiting_owner: "等你", waiting_other: "等别人", done: "完成",
  failed: "失败", timed_out: "超时",
};
export const OUTCOME: Record<string, string> = { ok: "成功", skipped: "跳过", blocked: "拦下", failed: "失败" };
export const OWNER_TIER: Record<string, string> = { important: "重要", nightly: "晚间汇总", info: "信息" };
export const LEVEL: Record<number, string> = { 0: "公开", 1: "熟人", 2: "项目内", 3: "信任", 4: "仅本人" };
export const EVENT_KIND: Record<string, string> = {
  message: "消息", timer: "定时到点", task_report: "执行者回报", system: "系统事件",
};
export const CLOSE_REASON: Record<string, string> = {
  single: "单条", mention: "提到助手", window: "窗口到时", max_size: "攒满", max_wait: "等太久",
  backfill_gap: "补收按原发时间切开",
};

// 路线五站：和架构图同样的分组。组由架构数据给出（组 id 即编号首字母），这里只决定五站怎么合并。
export const STATIONS = ["收发室", "总机", "主任／部门", "出口", "发出"] as const;
export type Station = (typeof STATIONS)[number];

// 给一批的流水账逐条定站：一律按接口给的模块所属组（group_id）归站；
// 只有“交给渠道发送”这一步单列为“发出”。控制台对话、值班这类入口算作收发室。
export function stationsOf(journal: JournalEntry[], groupOf: (module: string) => string): Station[] {
  return journal.map((j) => {
    if (j.action === "send") return "发出";
    const g = groupOf(j.module);
    if (g === "B") return "总机";
    if (g === "E") return "出口";
    if (g === "C" || g === "D" || g === "X" || g === "F") return "主任／部门";
    return "收发室";
  });
}

// 后端补上 result 前，从批次详情推算一批的结果（与设计 4.1 一致）
export function deriveResult(t: TraceResponse): BatchResult {
  const b = t.batch;
  const sends = t.sends.filter((s) => !s.id.startsWith("snd_auto_sticker_")
    && s.verdict?.reason !== "owner_already_replied");
  const caps = t.cap_calls;
  if (
    b.status === "failed" ||
    sends.some((s) => s.status === "failed" || s.status === "unknown") ||
    caps.some((c) => c.status === "failed" || c.status === "unknown") ||
    t.deliveries.some((d) => d.status === "failed" || d.last_error?.message === "no_reply_anomaly")
  )
    return "failed";
  if (sends.some((s) => s.status === "blocked") || caps.some((c) => c.status === "denied")) return "blocked";
  if (
    sends.some((s) => s.status === "waiting_ask") ||
    caps.some((c) => c.status === "waiting_ask") ||
    t.asks.some((a) => a.status === "open" && a.blocks)
  )
    return "waiting_ask";
  if (b.status === "waiting_judge") return "waiting_judge";
  if (b.status !== "done") return "in_progress";
  if (sends.some((s) => s.status === "deferred")) return "deferred";
  if (sends.some((s) => s.status === "dry_run")) return "dry_run";
  if (sends.some((s) => s.status === "sent")) return "sent";
  return "record_only";
}

// 出口理由前面若已带裁决词（如“拦下：”），在已写明裁决的位置去掉它
export function stripDecision(reason: string): string {
  return reason.replace(/^(拦下|放行|请示你|留到晚间)[：:]\s*/, "");
}

// 发送内容：文件条目显示为“文件：文件名”
export function contentText(c: { type: string; text?: string | null }): string {
  if (c.type === "file") return c.text ? `文件：${c.text}` : "文件";
  return c.text ?? "";
}

export function pct(v?: number | null): string {
  if (v === undefined || v === null) return "";
  const x = Math.round(v * 1000) / 10;
  // 小于 10% 的保留一位小数，便于比较低概率之间的差别
  if (x > 0 && x < 10) return `${x.toFixed(1)}%`;
  return `${Math.round(x)}%`;
}

const pad = (n: number) => String(n).padStart(2, "0");
export function timeShort(iso: string): string {
  const d = new Date(iso);
  const now = new Date();
  const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  if (d.toDateString() === now.toDateString()) return hm;
  return `${d.getMonth() + 1}月${d.getDate()}日 ${hm}`;
}
export function timeSec(iso: string): string {
  const d = new Date(iso);
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}
export function timeFull(iso: string): string {
  const d = new Date(iso);
  return `${d.getMonth() + 1}月${d.getDate()}日 ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}
export function untilText(iso: string): string {
  const ms = new Date(iso).getTime() - Date.now();
  if (ms <= 0) return "已到期";
  const min = Math.round(ms / 60000);
  if (min < 60) return `${min} 分钟后过期`;
  const h = Math.round(min / 60);
  if (h < 48) return `${h} 小时后过期`;
  const days = Math.round(h / 24);
  if (days >= 365) return "不过期";
  return `${days} 天后过期`;
}

// 中文与紧跟的西文之间留一个空格
export function join(a: string, b: string): string {
  return /^[A-Za-z0-9]/.test(b) || /[A-Za-z0-9]$/.test(a) ? `${a} ${b}` : a + b;
}
