import { useEffect, useState } from "react";
import { api } from "../api";
import { useLive, useLoad } from "../hooks";
import { useNames } from "../names";
import type { Presets } from "../types";
import { join, timeSec } from "../words";

type Sent = { key: string; at: string; how: string; text: string; batId?: string; accepted?: string[]; error?: string };
// 本次打开页面期间发过的消息，切换视图后仍保留
let history: Sent[] = [];

export function ComposePane({ mode, onMode, onOpen, onClose }: {
  mode: string;
  onMode: (m: "say" | "sim") => void;
  onOpen: (batId: string) => void;
  onClose: () => void;
}) {
  const [sent, setSent] = useState<Sent[]>(history);
  const update = (fn: (l: Sent[]) => Sent[]) => setSent((l) => (history = fn(l)));

  // 模拟渠道只返回收下的消息键，等新批次出现后对上号
  useLive((entries) => {
    const waiting = history.filter((s) => s.accepted && !s.batId);
    if (!waiting.length) return;
    const ids = [...new Set(entries.filter((e) => e.module === "A3" || e.action === "accept").map((e) => e.trace_id))];
    ids.forEach((id) =>
      api.trace(id).then((t) => {
        const keys = new Set(t.events.map((e) => (e as unknown as { dedup_key: string }).dedup_key));
        update((l) => l.map((s) => (s.accepted && !s.batId && s.accepted.some((k) => keys.has(k)) ? { ...s, batId: id } : s)));
      }, () => undefined),
    );
  });

  const isSim = mode === "sim";
  return (
    <div className="pane-body compose">
      <div className="compose-top">
        <div className="seg" role="tablist" aria-label="发消息方式">
          <button role="tab" aria-selected={!isSim} className={!isSim ? "on" : ""} onClick={() => onMode("say")}>对主任说</button>
          <button role="tab" aria-selected={isSim} className={isSim ? "on" : ""} onClick={() => onMode("sim")}>扮成别人</button>
        </div>
        <button className="link" onClick={onClose}>收起</button>
      </div>
      {isSim ? (
        <SimForm onSent={(s) => update((l) => [s, ...l])} />
      ) : (
        <SayForm onSent={(s) => update((l) => [s, ...l])} />
      )}
      {sent.length > 0 && (
        <section className="sec">
          <h3 className="sec-title">刚才发的</h3>
          <ul className="sent-list">
            {sent.map((s) => (
              <li key={s.key} className="sent">
                <span className="sent-time">{timeSec(s.at)}</span>
                <span className="sent-how">{s.how}</span>
                <span className="sent-text">{s.text}</span>
                {s.error ? (
                  <span className="bad-text">{s.error}</span>
                ) : s.batId ? (
                  <button className="link" onClick={() => onOpen(s.batId!)}>查看这一批</button>
                ) : (
                  <span className="muted">等待成批…</span>
                )}
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}

function useSubmit(run: () => Promise<Sent>, onSent: (s: Sent) => void) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const go = async () => {
    setBusy(true);
    setError(null);
    try {
      onSent(await run());
      return true;
    } catch (e) {
      setError((e as Error).message);
      return false;
    } finally {
      setBusy(false);
    }
  };
  return { busy, error, go };
}

const ctrlEnter = (fn: () => void) => (e: React.KeyboardEvent) => {
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
    e.preventDefault();
    fn();
  }
};

function SayForm({ onSent }: { onSent: (s: Sent) => void }) {
  const [text, setText] = useState("");
  const s = useSubmit(async () => {
    const r = await api.say(text.trim());
    return { key: r.evt_id, at: new Date().toISOString(), how: "对主任说", text: text.trim(), batId: r.bat_id };
  }, onSent);
  const submit = async () => {
    if (text.trim() && !s.busy && (await s.go())) setText("");
  };
  return (
    <form className="form" onSubmit={(e) => { e.preventDefault(); submit(); }}>
      <label className="field">
        <span className="field-label">内容</span>
        <textarea rows={4} value={text} onChange={(e) => setText(e.target.value)} onKeyDown={ctrlEnter(submit)} placeholder="例：帮我记一下明天下午三点开组会" autoFocus />
      </label>
      <div className="form-foot">
        {s.error && <span className="form-error" role="alert">{s.error}</span>}
        <button className="btn primary" type="submit" disabled={!text.trim() || s.busy} title="Ctrl+Enter 发送">
          {s.busy ? "正在发送…" : "发送"}
        </button>
      </div>
    </form>
  );
}

function SimForm({ onSent }: { onSent: (s: Sent) => void }) {
  const names = useNames();
  const channels = useLoad(() => api.simChannels(), []);
  const [channel, setChannel] = useState("");
  const [presets, setPresets] = useState<Presets | null>(null);
  const [presetError, setPresetError] = useState<string | null>(null);
  const [place, setPlace] = useState("");
  const [sender, setSender] = useState("");
  const [mention, setMention] = useState(false);
  const [text, setText] = useState("");
  const [reload, setReload] = useState(0);

  useEffect(() => {
    if (!channel && channels.data?.channels.length) setChannel(channels.data.channels[0]);
  }, [channels.data, channel]);
  useEffect(() => {
    if (!channel) return;
    setPresets(null);
    setPresetError(null);
    api.presets(channel).then(
      (p) => {
        setPresets(p);
        setPlace((cur) => (p.places.some((x) => x.id === cur) ? cur : p.places[0]?.id ?? ""));
        setSender((cur) => (p.senders.some((x) => x.account === cur) ? cur : p.senders[0]?.account ?? ""));
      },
      (e: Error) => setPresetError(e.message),
    );
  }, [channel, reload]);

  // 同名身份只列一次（后端改为按渠道返回之前的处理）
  const senders = (presets?.senders ?? []).filter((x, i, all) => all.findIndex((y) => y.display_name === x.display_name) === i);
  const placeObj = presets?.places.find((x) => x.id === place);
  const senderObj = presets?.senders.find((x) => x.account === sender);

  const s = useSubmit(async () => {
    const r = await api.simulate(channel, { place: placeObj, sender: senderObj, text: text.trim(), mentions_assistant: mention });
    return {
      key: r.accepted[0] ?? String(Date.now()),
      at: new Date().toISOString(),
      how: join(`${senderObj!.display_name}在`, placeObj!.title),
      text: text.trim(),
      accepted: r.accepted,
    };
  }, onSent);
  const ready = !!(text.trim() && placeObj && senderObj && !s.busy);
  const submit = async () => {
    if (ready && (await s.go())) setText("");
  };

  if (channels.error) return <p className="form-error">{channels.error}</p>;
  return (
    <form className="form" onSubmit={(e) => { e.preventDefault(); submit(); }}>
      <div className="form-grid">
        <label className="field">
          <span className="field-label">渠道</span>
          <select value={channel} onChange={(e) => setChannel(e.target.value)}>
            {(channels.data?.channels ?? []).map((c) => (
              <option key={c} value={c}>{names.channel(c) || "模拟渠道"}</option>
            ))}
          </select>
        </label>
        <label className="field">
          <span className="field-label">场所</span>
          <select value={place} onChange={(e) => setPlace(e.target.value)} disabled={!presets}>
            {(presets?.places ?? []).map((p) => (
              <option key={p.id} value={p.id}>{p.title}</option>
            ))}
          </select>
        </label>
        <label className="field">
          <span className="field-label">扮成谁</span>
          <select value={sender} onChange={(e) => setSender(e.target.value)} disabled={!presets}>
            {senders.map((p) => (
              <option key={p.account} value={p.account}>{p.display_name}</option>
            ))}
          </select>
        </label>
      </div>
      {presetError && (
        <p className="form-error" role="alert">
          {presetError} <button type="button" className="link" onClick={() => setReload((n) => n + 1)}>重试</button>
        </p>
      )}
      <label className="field">
        <span className="field-label">内容</span>
        <textarea rows={4} value={text} onChange={(e) => setText(e.target.value)} onKeyDown={ctrlEnter(submit)} placeholder="例：GPU 模拟器咋样了" />
      </label>
      <div className="form-foot">
        <label className="check">
          <input type="checkbox" checked={mention} onChange={(e) => setMention(e.target.checked)} />
          提到助手
        </label>
        {s.error && <span className="form-error" role="alert">{s.error}</span>}
        <button className="btn primary" type="submit" disabled={!ready} title="Ctrl+Enter 发送">
          {s.busy ? "正在发送…" : "发送"}
        </button>
      </div>
    </form>
  );
}
