import { useState, type ReactNode } from "react";
import { api } from "../api";
import { useNames } from "../names";
import { useLive, useLoad, useReset } from "../hooks";
import type { BatchResult, JournalEntry, TraceResponse } from "../types";
import { Notice, Section, Skeleton } from "../components/Bits";
import { AskCard } from "../components/AskCard";
import { Steps } from "../components/Steps";
import { Route, computeRoute } from "../components/Route";
import { NoticeItem, isNotice } from "../components/NoticeItem";
import { demoMark, demoWhy } from "../components/StepData";
import { describe, suggestedActions } from "../components/StepDescribe";
import { stationsOf, type Station } from "../words";
import { SendItem } from "../components/SendItem";
import {
  CAP_STATUS, DELIVERY_EXPECT, DELIVERY_STATUS, EVENT_KIND, LEVEL, RESULT_WORD,
  ROUTE_ACTION, TASK_STATUS, deriveResult, join, pct, stripDecision, timeFull,
} from "../words";

export function DetailPane({ id, result, title, categoryName }: { id: string; result?: BatchResult; title?: string; categoryName?: string }) {
  const detail = useLoad((signal) => api.trace(id, signal), [id]);
  useLive((entries) => {
    if (entries.some((entry) => entry.trace_id === id)) detail.reload();
  });
  useReset(() => {
    detail.setData(null);
    detail.reload();
  });

  if (detail.data?.batch.id !== id) {
    if (detail.error) return <div className="pane-body"><Notice tone="bad" text={`这一批没有取到：${detail.error}`} action="重试" onAction={detail.reload} /></div>;
    return <div className="pane-body"><Skeleton rows={4} /></div>;
  }
  return <Detail key={id} t={detail.data} given={result} title={title} categoryName={categoryName} onChanged={detail.reload} />;
}

function Detail({ t, given, title, categoryName, onChanged }: { t: TraceResponse; given?: BatchResult; title?: string; categoryName?: string; onChanged: () => void }) {
  const names = useNames();
  const b = t.batch;
  const result = given || deriveResult(t);
  const [hl, setHl] = useState<Station | null>(null);
  const [showAll, setShowAll] = useState(false);
  const journal = [...t.journal].sort((x, y) => x.at.localeCompare(y.at) || x.id.localeCompare(y.id));
  const stations = stationsOf(journal, names.groupOf);
  const stops = computeRoute(t, journal, stations, result, (id) => names.module(id) || names.node(id));
  const hasDemo = journal.some((j) => demoMark(j.detail as Record<string, unknown>));
  const tags = b.tags;
  const messages = t.events;
  const conclusion = conclusionLine(t, result, names);
  // 判断器不可用时直接交出去的批次：类别写“未经判断”，不显示把握
  const unjudged = !!categoryName && categoryName === names.category("unjudged") && b.status !== "waiting_judge";

  return (
    <div className="pane-body detail">
      <header className="d-head">
        {messages.map((e) => (
          <div key={e.id} className="d-msg">
            <div className="d-msg-meta">
              <span className="d-who">{e.sender?.display_name ?? (e.kind === "message" ? "" : "系统内部")}</span>
              {e.place && <span> · {e.place.title}</span>}
              {e.channel_id && names.channel(e.channel_id) && names.channel(e.channel_id) !== e.place?.title && <span> · {names.channel(e.channel_id)}</span>}
              <span className="d-time">{timeFull(e.occurred_at)}</span>
            </div>
            <p className="d-text">
              {e.kind !== "message" && !e.content.some((c) => c.text) && <span>{title || EVENT_KIND[e.kind]}</span>}
              {e.content.map((c, i) => (
                <span key={i}>{c.text ?? (c.type === "voice" ? e.enrich.transcript?.text ?? "［语音］" : c.type === "image" ? "［图片］" : "［文件］")}</span>
              ))}
              {e.disposition === "ignored" && <span className="muted">（助手自己的号发出，不处理）</span>}
            </p>
          </div>
        ))}
      </header>

      <div className={`verdict r-${result}`}>
        <span className="verdict-word">{RESULT_WORD[result]}</span>
        {conclusion && <span className="verdict-text">{conclusion}</span>}
      </div>
      <Route stops={stops} active={hl} onPick={setHl} />
      {hasDemo && (
        <p className="demo-line">
          <span className="demo">含演示数据</span>
        </p>
      )}

      {t.sends.length > 0 && (
        <Section title="要发的话">
          <ul className="items">
            {t.sends.filter((s) => !isNotice(t, s)).map((s) => (
              <SendItem key={s.id} s={s} t={t} onAnswered={onChanged} reasonShown={result === "blocked" && s.id === t.sends.find((x) => x.status === "blocked")?.id} />
            ))}
            {t.sends.filter((s) => isNotice(t, s)).map((s) => (
              <NoticeItem key={s.id} s={s} t={t} />
            ))}
          </ul>
        </Section>
      )}

      {tags && messages.some((e) => e.kind === "message") && (
        <Section title="判断">
          <dl className="judge">
            {messages.some((e) => e.kind === "message") && (
              <>
                <JudgeRow label="发言人" entries={pickSteps(journal, (d) => d.kind === "lookup", true)}>
                  {names.person(tags.person.person_id) || messages[0]?.sender?.display_name || "没认出"}
                  <span className="muted">{tags.person.known ? ` · 等级：${LEVEL[tags.person.level] ?? tags.person.level}` : " · 花名册里没有"}</span>
                </JudgeRow>
              </>
            )}
            {messages.some((e) => e.kind === "message") && (
              <>
            {(tags.matter.category !== "unknown" || b.status === "waiting_judge" || unjudged) && (
              <>
            <JudgeRow label="什么事" entries={pickSteps(journal, (d) => d.kind === "judge" && ["matter", "about_owner", "needs_action", "urgent"].includes(d.question_id), false)}>
              {unjudged ? categoryName : names.category(tags.matter.category) || "未归类"}
              {tags.matter.category !== "unknown" && tags.matter.category !== "untranscribed" && (
                <span className="muted"> · 和你有关 {pct(tags.matter.about_owner)} · 需要处理 {pct(tags.matter.needs_action)}</span>
              )}
            </JudgeRow>
              </>
            )}
            {(tags.owner_node.length > 0 || b.status === "waiting_judge") && (
              <>
            <JudgeRow label="归属" entries={[...pickSteps(journal, (d) => d.kind === "judge" && d.question_id === "owner_node", false), ...pickSteps(journal.filter((j) => j.module === "B3"), (d) => d.kind === "route", true)]}>
              {tags.owner_node.length === 0 ? "等补判后再定" : tags.owner_node.slice(0, 3).map((o, i) => (
                <span key={o.node_id}>
                  {i > 0 && "；"}
                  {names.node(o.node_id)}
                  <span className="muted"> · {o.by === "binding" ? "按场所绑定" : `把握 ${pct(o.confidence)}`}</span>
                </span>
              ))}
            </JudgeRow>
              </>
            )}
              </>
            )}
            {tags.actions && Object.keys(tags.actions).length > 0 && (
              <JudgeRow label="助手建议的动作" entries={pickSteps(journal, (d) => d.kind === "action_suggestions", true)}>
                {suggestedActions(tags.actions)}<span className="muted"> · 只记录，未执行</span>
              </JudgeRow>
            )}
            <JudgeRow label="分流" entries={pickSteps(journal, (d) => d.kind === "route" && !!d.action, true)}>
              {ROUTE_ACTION[tags.route.action]}
              {tags.route.node_id && !(tags.route.action === "director" && names.node(tags.route.node_id) === "主任") && ` ${names.node(tags.route.node_id)}`}
              {tags.route.reason && <span className="muted"> · {tags.route.reason}</span>}
            </JudgeRow>
          </dl>
        </Section>
      )}

      <Section
        title="经过"
        extra={
          <>
            {b.config_version ? `第 ${b.config_version} 版配置` : ""}
            <label className="check all-toggle">
              <input type="checkbox" checked={showAll} onChange={(e) => setShowAll(e.target.checked)} />
              显示全部记录
            </label>
          </>
        }
      >
        <Steps journal={journal} stations={stations} highlight={hl} showAll={showAll} place={t.events.find((e) => e.place)?.place?.title} />
      </Section>

      <Others t={t} onChanged={onChanged} />
    </div>
  );
}

function Others({ t, onChanged }: { t: TraceResponse; onChanged: () => void }) {
  const names = useNames();
  // 卡住发送申请的请示已在“要发的话”里就地显示
  const sendAskIds = new Set(t.sends.map((s) => s.verdict?.ask_id).filter(Boolean));
  const asks = t.asks.filter((a) => !sendAskIds.has(a.id) && !(a.blocks && "snd_id" in a.blocks && t.sends.some((s) => s.id === (a.blocks as { snd_id: string }).snd_id)));
  const any = asks.length + t.cap_calls.length + t.deliveries.length + t.tasks.length > 0;
  if (!any) return null;
  return (
    <Section title="其他相关">
      <ul className="items">
        {asks.map((a) => (
          <li key={a.id} className="item"><AskCard ask={a} trace={t} inDetail onAnswered={onChanged} /></li>
        ))}
        {t.cap_calls.map((c) => (
          <li key={c.id} className="item line">
            <span className="item-kind">能力调用</span>
            <span className="item-main">{names.capability(c.capability_id, t, c.id) || "一次能力调用"}</span>
            <span className={`item-state c-${c.status}`}>{CAP_STATUS[c.status]}</span>
            {c.last_error && <span className="item-sub bad-text">{c.last_error.message}</span>}
          </li>
        ))}
        {t.deliveries.map((d) => (
          <li key={d.id} className="item line">
            <span className="item-kind">派送</span>
            <span className="item-main">{join(join("交给", names.node(d.node_id)), DELIVERY_EXPECT[d.expect])}</span>
            <span className={`item-state d-${d.status}`}>{DELIVERY_STATUS[d.status]}</span>
            {d.last_error && <span className="item-sub bad-text">{d.last_error.message}</span>}
          </li>
        ))}
        {t.tasks.map((k) => (
          <li key={k.id} className="item line">
            <span className="item-kind">任务</span>
            <span className="item-main">{k.title}{k.last_note && <span className="muted"> · {k.last_note}</span>}</span>
            <span className={`item-state k-${k.status}`}>{TASK_STATUS[k.status]}</span>
          </li>
        ))}
      </ul>
    </Section>
  );
}

function conclusionLine(t: TraceResponse, result: string, names: ReturnType<typeof useNames>): string {
  const b = t.batch;
  const lastFail = [...t.journal].reverse().find((j) => j.outcome === "failed");
  switch (result) {
    case "failed":
      if (t.deliveries.some((d) => d.last_error?.message === "no_reply_anomaly"))
        return "异常未回（需排查）";
      return b.last_error?.message ?? lastFail?.summary ?? "";
    case "blocked": {
      const s = t.sends.find((x) => x.status === "blocked");
      const step = [...t.journal].reverse().find((j) => j.outcome === "blocked" && (!s || j.refs.snd_id === s.id))
        ?? [...t.journal].reverse().find((j) => j.outcome === "blocked");
      // 停在哪一站由路线表示，这里只写理由
      return stripDecision(s?.verdict?.reason ?? step?.summary ?? "");
    }
    case "waiting_ask": {
      const a = t.asks.find((x) => x.status === "open");
      return a ? `#${a.code} ${a.question}` : "";
    }
    case "waiting_judge": {
      // 失败的是判断那一步；分流只是登记暂缓
      const fj = [...t.journal].reverse().find((j) => j.action === "judge" && j.outcome === "failed") ?? lastFail;
      if (!fj) return "";
      const why = (fj.detail as { error?: { message?: string } }).error?.message || "判断器不可用";
      return `${why}，已暂缓，等恢复后补判`;
    }
    case "in_progress":
      return "";
    case "deferred":
      return "今晚随晚间汇总一起发给你";
    case "sent": {
      const sent = t.sends.filter((s) => s.status === "sent");
      const outward = sent.filter((s) => !("owner_tier" in s.target));
      const main = outward.length ? outward : sent;
      const where = [...new Set(main.map((s) => names.target(s.target, t)))].join("、");
      const extra = outward.length ? sent.length - outward.length : 0;
      return join("发给", where) + (main.length > 1 ? `，共 ${main.length} 条` : "") + (extra ? `；另有 ${extra} 条通知你本人` : "");
    }
    case "record_only":
      if (b.tags?.route.action === "record_only") return `有意不回（${b.tags.route.reason}）`;
      if (t.journal.some((j) => (j.detail as { reason?: string } | null)?.reason === "owner_already_replied"))
        return "有意不回（本人已回复）";
      return "";
    default:
      return "";
  }
}

// 判断区里的一行：有结构化明细时可以点开，看这一步的全部数据（与经过里同一个组件）
function JudgeRow({ label, entries, children }: { label: string; entries: JournalEntry[]; children: ReactNode }) {
  const names = useNames();
  const [open, setOpen] = useState(false);
  const can = entries.length > 0;
  const toggle = can ? () => setOpen((v) => !v) : undefined;
  return (
    <>
      <dt className={can ? "can" : undefined} onClick={toggle}>{label}</dt>
      <dd className={can ? "can" : undefined} onClick={toggle} role={can ? "button" : undefined} aria-expanded={can ? open : undefined}>
        {children}
        {can && <span className="caret">{open ? "收起" : "看全部数据"}</span>}
      </dd>
      {open && (
        <div className="judge-more">
          {entries.map((e) => (
            <div key={e.id} className="step-block">
              {entries.length > 1 && <div className="step-block-title">{(e.detail as { question?: string }).question || e.summary}</div>}
              {demoMark(e.detail) && <div className="demo-note">{demoWhy(e.detail as Record<string, unknown>)}</div>}
              {describe(e, e.summary, names, { place: undefined }).body}
            </div>
          ))}
        </div>
      )}
    </>
  );
}

// 取某类明细：最后一条，或（判断）最后一次请求里 at 相同的那几条
function pickSteps(journal: JournalEntry[], match: (d: Record<string, any>) => boolean, single: boolean): JournalEntry[] {
  const hits = journal.filter((j) => match((j.detail ?? {}) as Record<string, any>));
  if (!hits.length) return [];
  const last = hits[hits.length - 1];
  return single ? [last] : hits.filter((j) => j.at === last.at);
}
