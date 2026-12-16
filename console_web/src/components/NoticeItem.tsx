import { useState } from "react";
import type { SendRequest, TraceResponse } from "../types";
import { OWNER_TIER, SEND_STATUS, contentText } from "../words";

// 发给你本人的通知（请示通知等）：这批另有对外要发的话或请示时，默认收成一行
export function isNotice(t: TraceResponse, s: SendRequest): boolean {
  if (!("owner_tier" in s.target)) return false;
  const hasOutward = t.sends.some((x) => !("owner_tier" in x.target));
  return hasOutward || t.asks.length > 0;
}

export function NoticeItem({ s, t }: { s: SendRequest; t: TraceResponse }) {
  const [open, setOpen] = useState(false);
  const tier = "owner_tier" in s.target ? OWNER_TIER[s.target.owner_tier] ?? "" : "";
  // 发往哪个渠道：取这条发送申请的发送明细
  const sendStep = t.journal.find((j) => j.refs.snd_id === s.id && (j.detail as { kind?: string }).kind === "send");
  const d = (sendStep?.detail ?? {}) as { channel?: { name?: string }; place?: { name?: string } };
  const where = [d.channel?.name, d.place?.name].filter(Boolean).join(" · ");
  const status = s.status === "sent" ? "已通知你本人" : `通知你本人：${SEND_STATUS[s.status] ?? ""}`;
  return (
    <li className="item notice-row">
      <button className="notice-btn" onClick={() => setOpen((v) => !v)} aria-expanded={open}>
        <span className="cell t-strong">{status}</span>
        {tier && <span className="cell"><span className="cell-sep">｜</span>{tier}档</span>}
        {where && <span className="cell"><span className="cell-sep">｜</span>{where}</span>}
        <span className="step-caret">{open ? "▾" : "▸"}</span>
      </button>
      {open && <blockquote className="quote">{s.content.map(contentText).join("\n")}</blockquote>}
    </li>
  );
}
