import { api } from "../api";
import { useLive, useLoad, useNav, useReset } from "../hooks";
import { Notice, Section, Skeleton } from "../components/Bits";
import type { FollowUp } from "../types";
import { timeShort } from "../words";

const PARAMETER_NAME: Record<string, string> = {
  "followup.reply_counts_any": "任何回复都算回执",
  "followup.cross_conversation_merge": "合并群点名和私聊",
  "followup.merge_window_minutes": "跨会话合并窗口（分钟）",
  "followup.max_extra_reminders": "最多再催次数",
  "followup.cross_platform_merge": "跨平台合并",
};

const TIER: Record<string, string> = { high: "高", normal: "普通", low: "低", teacher: "老师", lenient_teacher: "宽松老师", general: "一般人" };
const STATUS: Record<string, string> = {
  waiting: "等你回复", replied: "你已回复", overdue: "已到期", lapsed: "超龄，只记录", cancelled: "已取消",
};
const TRIGGER: Record<string, string> = { judge: "判断器建议", mention: "有人找你", stand_in: "忙碌期间亲密联系人私聊" };
const pairs = (table: Record<string, number>, names: Record<string, string> = {}) =>
  Object.entries(table).map(([k, v]) => `${names[k] ?? k} ${v}`).join("、") || "无";
const STOP: Record<string, string> = {
  owner_replied: "你已回复", reminder_dry_run: "演习未发", reminder_held: "历史记录，未发送",
  reminder_sent: "已提醒", reminder_failed: "发送失败", backfill_overdue: "断线补收时已过期", recovered_overdue: "到期太久才查到",
  folded: "场所已折叠",
};

function countBy(items: FollowUp[]) {
  const out: Record<string, number> = {};
  for (const it of items) out[it.tier] = (out[it.tier] ?? 0) + 1;
  return out;
}

function minutes(s?: number | null) {
  if (s == null) return "";
  const m = Math.round(Math.abs(s) / 60);
  return m < 1 ? "不到 1 分钟" : `${m} 分钟`;
}

function replyText(it: FollowUp) {
  if (!it.replied_at) return it.status === "waiting" ? "还没回" : "没有回";
  const late = it.reply_after_due_s ?? 0;
  return late > 0 ? `${timeShort(it.replied_at)} 回了，到期后 ${minutes(late)}` : `${timeShort(it.replied_at)} 回了，提前 ${minutes(late)}`;
}

export function FollowUpsView() {
  const { go } = useNav();
  const data = useLoad(() => api.followups(), []);
  useLive(() => data.reload());
  useReset(() => data.reload());
  const s = data.data?.stats;
  const items = data.data?.items ?? [];
  const reminded = items.filter((i) => i.status === "overdue");

  return (
    <div className="page">
      <div className="page-head">
        <h2 className="page-title">没回就催</h2>
        {data.data && (
          <span className="page-sub">
            {data.data.enabled ? "记录中" : "已关闭"} · {data.data.dry_run ? "演习模式，只记录不发" : "出口未开演习模式，计时提醒一律不发"}
          </span>
        )}
      </div>
      {data.data?.settings && data.data.settings.length > 0 && (
        <Section title="计时设置">
          <ul className="digest-items">
            {data.data.settings.map(({ key, value, guide_id, active }) => (
              <li key={key} className="digest-item">
                <span>{PARAMETER_NAME[key] ?? key}：{typeof value === "boolean" ? (value ? "是" : "否") : value}</span>
                <div className="digest-meta">
                  <span>{guide_id ?? "默认值"}</span>{!active && <span>当前不执行</span>}
                </div>
              </li>
            ))}
          </ul>
        </Section>
      )}
      {data.error && !data.data ? (
        <Notice tone="bad" text={data.error} action="重试" onAction={data.reload} />
      ) : !data.data || !s ? (
        <Skeleton rows={3} />
      ) : s.total === 0 ? (
        <Notice text="还没有需要等回复的消息" />
      ) : (
        <>
          <Section title="统计" extra={`${s.total} 件`}>
            <p className="digest-text">
              到期 {s.reminded} 次（之后你回了 {s.reminded_then_replied}、仍没回 {s.reminded_no_reply}）；
              到期前就回了 {s.replied_in_time}；到期后才回且未提醒 {s.replied_late}；超龄只记录 {s.lapsed}；还在等 {s.waiting}。
              全部按档位：{pairs(s.by_tier, TIER)}；按原因：{pairs(s.by_trigger, TRIGGER)}；按场所：{pairs(s.by_place)}。
            </p>
            <p className="digest-text">
              到期档位：{pairs(s.reminded_by_tier, TIER)}；原因：{pairs(s.reminded_by_trigger, TRIGGER)}；场所：{pairs(s.reminded_by_place)}。
            </p>
          </Section>
          {reminded.length > 0 && (
            <Section title="已到期" extra={`${reminded.length} 次 · ${Object.entries(countBy(reminded)).map(([k, v]) => `${TIER[k] ?? k} ${v}`).join("、")}`}>
              <ul className="digest-items">
                {reminded.map((it) => <Row key={it.id} it={it} onOpen={() => go("traces", { bat: it.bat_id })} />)}
              </ul>
            </Section>
          )}
          <Section title="全部" extra={`${items.length} 件`}>
            <ul className="digest-items">
              {items.map((it) => <Row key={it.id} it={it} onOpen={() => go("traces", { bat: it.bat_id })} />)}
            </ul>
          </Section>
        </>
      )}
    </div>
  );
}

function Row({ it, onOpen }: { it: FollowUp; onOpen: () => void }) {
  return (
    <li className="digest-item">
      <p className="digest-text">
        <strong>{it.person_name}</strong>（{TIER[it.tier] ?? it.tier}，{minutes(it.timeout_s)}）在「{it.place_title || "会话"}」：{it.question_text || "（无文字）"}
      </p>
      <div className="digest-meta">
        <span>{STATUS[it.status] ?? it.status}{it.stop_reason ? `：${STOP[it.stop_reason] ?? it.stop_reason}` : ""}</span>
        <span>{timeShort(it.started_at)} 问，{timeShort(it.due_at)} 到期</span>
        <span>{replyText(it)}</span>
        <span>{it.triggers.map((t) => TRIGGER[t] ?? t).join("、")}</span>
        {it.backfill && <span>断线补收</span>}
        <button className="link" onClick={onOpen}>查看这一批</button>
      </div>
    </li>
  );
}
