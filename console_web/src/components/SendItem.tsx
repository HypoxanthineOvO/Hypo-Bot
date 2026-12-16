import { useNames } from "../names";
import type { SendRequest, TraceResponse } from "../types";
import { DECIDED_BY, DECISION, SEND_KIND, SEND_STATUS, contentText, stripDecision } from "../words";
import { AskCard } from "./AskCard";

// 一条发送申请：发给谁、内容、状态、出口裁决；卡在请示上时就地答复
export function SendItem({ s, t, onAnswered, reasonShown }: { s: SendRequest; t: TraceResponse; onAnswered: () => void; reasonShown?: boolean }) {
  const names = useNames();
  const gateStep = t.journal.find((j) => j.refs.snd_id === s.id && (j.outcome === "blocked" || j.action === "gate"));
  const stopStep = ["blocked", "waiting_ask"].includes(s.status) ? t.journal.find((j) => j.refs.snd_id === s.id && j.outcome === "blocked") : undefined;
  const ask = t.asks.find((a) => a.id === s.verdict?.ask_id || (a.blocks && "snd_id" in a.blocks && a.blocks.snd_id === s.id));
  const failed = s.verdict?.failed_labels.map((l) => names.infoClass(l.info_class)).filter(Boolean) ?? [];
  const from = names.node(s.from_node);
  const v = s.verdict;
  const abnormal = ["blocked", "waiting_ask", "failed", "unknown"].includes(s.status);

  return (
    <li className={`item send${abnormal ? " abnormal" : ""}`}>
      <div className="send-head">
        <span className="send-target">
          {from && <span className="muted">{from} → </span>}
          {names.target(s.target, t)}
          <span className="muted"> · {SEND_KIND[s.kind]}</span>
        </span>
        <span className={`send-state s-${s.status}`}>{SEND_STATUS[s.status]}</span>
      </div>
      <blockquote className="quote">
        {s.content.map((c, i) => (
          <span key={i}>{contentText(c)}</span>
        ))}
      </blockquote>
      {v && (
        <p className="send-verdict">
          <span className="sv-label">出口</span>
          {stopStep ? `在${names.moduleLabel(stopStep.module)}${DECISION[v.decision]}` : gateStep && v.decision !== "allow" ? `${names.moduleLabel(gateStep.module)}：${DECISION[v.decision]}` : DECISION[v.decision]}
          <span className="muted">（{DECIDED_BY[v.decided_by]}）</span>
          {v.reason && !reasonShown && <span>：{stripDecision(v.reason)}</span>}
          {failed.length > 0 && <span className="muted"> · 没通过：{failed.join("、")}</span>}
        </p>
      )}
      {s.last_error && <p className="send-verdict bad-text">{s.last_error.message}</p>}
      {ask && (
        <div className="send-ask">
          <AskCard ask={ask} trace={t} inDetail hideBlocked onAnswered={onAnswered} />
        </div>
      )}
    </li>
  );
}
