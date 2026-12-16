import { useEffect, useId, useState } from "react";
import { api } from "../api";
import { ChangeDiff } from "./ChangeDiff";
import { useNav } from "../hooks";
import { useNames } from "../names";
import type { Ask, TraceResponse } from "../types";
import { ASK_STATUS, CAP_STATUS, SEND_KIND, SEND_STATUS, URGENCY, contentText, join, timeShort, untilText } from "../words";

// 请示：请示视图和批次详情共用。待答复的就地答复。
export function AskCard({ ask, trace, inDetail, onAnswered, focused, hideBlocked }: {
  ask: Ask;
  trace?: TraceResponse;
  inDetail?: boolean;
  focused?: boolean;
  hideBlocked?: boolean;
  onAnswered?: (a: Ask) => void;
}) {
  const { go } = useNav();
  const [current, setCurrent] = useState(ask);
  const [ctx, setCtx] = useState<TraceResponse | undefined>(trace);
  useEffect(() => setCurrent(ask), [ask]);
  useEffect(() => {
    if (trace) setCtx(trace);
    else if (ask.blocks && !ctx) api.trace(ask.trace_id).then(setCtx, () => undefined);
  }, [ask.trace_id, ask.blocks, trace, ctx]);

  const a = current;
  const open = a.status === "open";
  return (
    <article className={`ask${open ? " open" : ""}${focused ? " focused" : ""}`} id={`ask-${a.code}`}>
      <header className="ask-head">
        <span className="ask-code">#{a.code}</span>
        <span className={`ask-status s-${a.status}`}>{ASK_STATUS[a.status]}</span>
        {open && <span className="ask-urgency">{URGENCY[a.urgency]}</span>}
        <span className="ask-time">{open ? untilText(a.expires_at) : a.status === "expired" ? `${timeShort(a.expires_at)} 过期` : ""}</span>
        {!inDetail && <button className="link ask-open" onClick={() => go("traces", { bat: a.trace_id })}>查看这一批</button>}
      </header>
      <p className="ask-q">{a.question}</p>
      <dl className="ask-ctx">
        {a.context.who && (<><dt>谁</dt><dd>{a.context.who}</dd></>)}
        {a.context.where && (<><dt>在哪</dt><dd>{a.context.where}</dd></>)}
        {a.context.quote && (<><dt>原话</dt><dd>“{a.context.quote}”</dd></>)}
        {a.context.guess && (<><dt>助手的判断</dt><dd>{a.context.guess}</dd></>)}
        {!hideBlocked && <Blocked ask={a} trace={ctx} />}
      </dl>
      {a.change && <ChangeDiff change={a.change} />}
      {open ? (
        <AnswerForm ask={a} onDone={(next) => { setCurrent(next); onAnswered?.(next); }} />
      ) : a.answer ? (
        <p className="ask-answer">
          你选了：<strong>{a.answer.choice}</strong>
          {a.answer.note && <span className="ask-note"> · {a.answer.note}</span>}
        </p>
      ) : a.status === "expired" ? (
        <p className="ask-answer muted">没有答复，{a.blocks ? "卡住的动作没有执行" : a.default_option ? `按默认选项“${a.default_option}”处理` : "已过期"}</p>
      ) : null}
    </article>
  );
}

function Blocked({ ask, trace }: { ask: Ask; trace?: TraceResponse }) {
  const names = useNames();
  if (!ask.blocks) return null;
  if ("snd_id" in ask.blocks) {
    const id = ask.blocks.snd_id;
    const s = trace?.sends.find((x) => x.id === id);
    return (
      <>
        <dt>卡住的动作</dt>
        <dd>
          {s ? (
            <>
              {join("一条发给", names.target(s.target, trace))}的{SEND_KIND[s.kind]}（{SEND_STATUS[s.status]}）
              <blockquote className="quote">{s.content.map(contentText).join("\n")}</blockquote>
            </>
          ) : (
            "一条待发的消息"
          )}
        </dd>
      </>
    );
  }
  if ("tsk_id" in ask.blocks) {
    const tskId = ask.blocks.tsk_id;
    const t = trace?.tasks.find((x) => x.id === tskId);
    const kindLabels: Record<string, string> = {
      config_change: "修改配置",
      service_restart: "重启服务",
      data_write: "写入业务数据",
    };
    const kindText = ask.blocks.action_kind ? (kindLabels[ask.blocks.action_kind] ?? "后台敏感操作") : "后台敏感操作";
    return (
      <>
        <dt>卡住的后台操作</dt>
        <dd>{t ? `${kindText} · ${t.title}` : `${kindText}（${tskId}）`}</dd>
      </>
    );
  }
  const capId = ask.blocks.cap_id;
  const c = trace?.cap_calls.find((x) => x.id === capId);
  return (
    <>
      <dt>卡住的动作</dt>
      <dd>{c ? `${names.capability(c.capability_id, trace, c.id) || "一次能力调用"}（${CAP_STATUS[c.status]}）` : "一次能力调用"}</dd>
    </>
  );
}

function AnswerForm({ ask, onDone }: { ask: Ask; onDone: (a: Ask) => void }) {
  const [choice, setChoice] = useState("");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const uid = useId();
  const submit = async () => {
    if (!choice) return;
    setBusy(true);
    setError(null);
    try {
      const r = await api.answer(ask.id, choice, note.trim() || undefined);
      onDone(r.ask);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <form className="answer" onSubmit={(e) => { e.preventDefault(); submit(); }}>
      <fieldset className="choices">
        <legend>你的答复</legend>
        {ask.options.map((o) => (
          <label key={o} className={`choice${choice === o ? " on" : ""}`}>
            <input type="radio" name={`${uid}-c`} value={o} checked={choice === o} onChange={() => setChoice(o)} />
            {o}
          </label>
        ))}
      </fieldset>
      <div className="answer-row">
        <label className="field grow">
          <span className="field-label">备注（可不填）</span>
          <input value={note} onChange={(e) => setNote(e.target.value)} />
        </label>
        <button className="btn primary" disabled={!choice || busy} type="submit">
          {busy ? "正在提交…" : "提交答复"}
        </button>
      </div>
      {error && <p className="form-error" role="alert">{error}</p>}
    </form>
  );
}
