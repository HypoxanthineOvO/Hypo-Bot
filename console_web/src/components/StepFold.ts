// 经过区默认的整理规则：哪些记录不单独成行、并到哪一行。
// 打开“显示全部记录”时不做这些整理，逐条原样列出。
import type { JournalEntry } from "../types";

type D = Record<string, any>;
const det = (j: JournalEntry) => (j.detail ?? {}) as D;

// 不单独成行，也不并到别处：没有语音时的语音转文字
export function isOmitted(j: JournalEntry): boolean {
  return j.module === "A2" && j.outcome === "skipped" && !det(j).kind;
}

// 并到前一行的记录：会话的结束标记；发送记录（E4）对前一步裁决或发送结果的记账
export function foldTarget(j: JournalEntry): "end" | "recorded" | null {
  const d = det(j);
  if (j.action === "session_output" && d.type === "turn_end") return "end";
  if (j.module === "E4" && !d.kind) return "recorded";
  return null;
}
