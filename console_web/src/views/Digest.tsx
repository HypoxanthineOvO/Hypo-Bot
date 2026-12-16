import { api } from "../api";
import { useLive, useLoad, useNav, useReset } from "../hooks";
import { useNames } from "../names";
import { Notice, Section, Skeleton } from "../components/Bits";
import { AskCard } from "../components/AskCard";
import type { DigestItem } from "../types";
import { timeShort } from "../words";

export function DigestView() {
  const { go } = useNav();
  const names = useNames();
  const digest = useLoad(() => api.digest(), []);
  useLive(() => digest.reload());
  useReset(() => digest.reload());

  const items = digest.data?.items ?? [];
  const asks = (digest.data?.asks ?? []).filter((a) => a.status === "open");
  const groups = digest.data?.groups ?? [];
  const questions = digest.data?.deadline_questions ?? [];
  const topics = new Map<string, DigestItem[]>();
  for (const it of items) topics.set(it.topic, [...(topics.get(it.topic) ?? []), it]);
  // 汇总条目只记了发送申请；查看所属批次时用它在列表里定位
  const openItem = async (it: DigestItem) => {
    if (it.trace_id) return go("traces", { bat: it.trace_id });
    const r = await api.traces({ limit: 100 });
    for (const s of r.items) {
      const t = await api.trace(s.batch.id);
      if (t.sends.some((x) => x.id === it.snd_id)) return go("traces", { bat: t.batch.id });
    }
  };

  return (
    <div className="page">
      <div className="page-head">
        <h2 className="page-title">晚间汇总</h2>
        {items.length > 0 && <span className="page-sub">今晚 23:30 发给你 · {items.length} 条</span>}
      </div>
      {digest.error && !digest.data ? (
        <Notice tone="bad" text={digest.error} action="重试" onAction={digest.reload} />
      ) : !digest.data ? (
        <Skeleton rows={3} />
      ) : items.length === 0 && asks.length === 0 && groups.length === 0 && questions.length === 0 ? (
        <Notice text="今晚还没有要汇总的内容" />
      ) : (
        <>
          {[...topics.entries()].map(([topic, list]) => (
            <Section key={topic} title={topic} extra={`${list.length} 条`}>
              <ul className="digest-items">
                {list.map((it) => (
                  <li key={it.snd_id} className="digest-item">
                    <p className="digest-text">{it.text}</p>
                    <div className="digest-meta">
                      <span>{names.node(it.from_node)}记下</span>
                      <span>{timeShort(it.created_at)}</span>
                      <button className="link" onClick={() => openItem(it)}>查看这一批</button>
                    </div>
                  </li>
                ))}
              </ul>
            </Section>
          ))}
          {groups.map((g) => (
            <Section key={g.place_key} title={`分群小结：${g.title}`} extra={`今天 ${g.message_count} 条`}>
              <ul className="digest-items">
                {g.points.map((p) => <li key={p} className="digest-item"><p className="digest-text">{p}</p></li>)}
                {g.highlights.map((h, i) => (
                  <li key={h} className="digest-item">
                    <p className="digest-text">{h}</p>
                    {g.bat_ids[i] && (
                      <div className="digest-meta">
                        <button className="link" onClick={() => go("traces", { bat: g.bat_ids[i] })}>查看这一批</button>
                      </div>
                    )}
                  </li>
                ))}
                {g.hint && <li className="digest-item"><p className="digest-text">建议：{g.hint}（只做建议，未转发）</p></li>}
              </ul>
            </Section>
          ))}
          {asks.length > 0 && (
            <Section title="晚间一起问的请示" extra={`${asks.length} 条`}>
              <div className="ask-list">
                {asks.map((a) => <AskCard key={a.id} ask={a} onAnswered={digest.reload} />)}
              </div>
            </Section>
          )}
          {questions.length > 0 && (
            <Section title="待问截止" extra="只记录，不发送">
              <p className="digest-text">{digest.data.deadline_question_prompt}</p>
              <ul className="digest-items">
                {questions.map((q) => (
                  <li key={q.event_id} className="digest-item">
                    <p className="digest-text">{q.title}</p>
                    <button className="link" onClick={() => go("traces", { bat: q.bat_id })}>查看这一批</button>
                  </li>
                ))}
              </ul>
            </Section>
          )}
          {digest.data.text && (
            <Section title="将要发出的整段文字">
              <pre className="digest-preview">{digest.data.text}</pre>
            </Section>
          )}
        </>
      )}
    </div>
  );
}
