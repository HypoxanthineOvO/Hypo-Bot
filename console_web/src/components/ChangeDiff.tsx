import { useState } from "react";
import type { AskChange } from "../types";

type Op = { t: "same" | "del" | "add"; s: string };

// 两段序列的最长公共子序列，返回逐项的同、删、增
function lcs<T>(a: T[], b: T[], eq: (x: T, y: T) => boolean): { t: "same" | "del" | "add"; a?: T; b?: T }[] {
  const n = a.length, m = b.length;
  const dp = Array.from({ length: n + 1 }, () => new Uint32Array(m + 1));
  for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--) dp[i][j] = eq(a[i], b[j]) ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
  const out: { t: "same" | "del" | "add"; a?: T; b?: T }[] = [];
  let i = 0, j = 0;
  while (i < n && j < m) {
    if (eq(a[i], b[j])) { out.push({ t: "same", a: a[i], b: b[j] }); i++; j++; }
    else if (dp[i + 1][j] >= dp[i][j + 1]) out.push({ t: "del", a: a[i++] });
    else out.push({ t: "add", b: b[j++] });
  }
  while (i < n) out.push({ t: "del", a: a[i++] });
  while (j < m) out.push({ t: "add", b: b[j++] });
  return out;
}

function charDiff(a: string, b: string): Op[] {
  const A = [...a], B = [...b];
  if (A.length * B.length > 4_000_000) return [{ t: "del", s: a }, { t: "add", s: b }];
  const ops: Op[] = [];
  for (const x of lcs(A, B, (p, q) => p === q)) {
    const t = x.t, s = (t === "add" ? x.b : x.a) as string;
    const last = ops[ops.length - 1];
    if (last && last.t === t) last.s += s;
    else ops.push({ t, s });
  }
  return ops;
}

type Block = { kind: "same"; text: string } | { kind: "changed"; before: Op[]; after: Op[] };

function blocks(before: string, after: string): Block[] {
  const pa = before ? before.split(/\n+/) : [];
  const pb = after ? after.split(/\n+/) : [];
  const out: Block[] = [];
  let pendDel: string[] = [], pendAdd: string[] = [];
  const flush = () => {
    if (!pendDel.length && !pendAdd.length) return;
    // 相邻改动的几段合在一起逐字比较：一段拆成两段、两段并成一段时也能看出实际增删
    const ops = charDiff(pendDel.join("\n"), pendAdd.join("\n"));
    out.push({ kind: "changed", before: ops.filter((o) => o.t !== "add"), after: ops.filter((o) => o.t !== "del") });
    pendDel = []; pendAdd = [];
  };
  for (const x of lcs(pa, pb, (p, q) => p === q)) {
    if (x.t === "same") { flush(); out.push({ kind: "same", text: x.a as string }); }
    else if (x.t === "del") pendDel.push(x.a as string);
    else pendAdd.push(x.b as string);
  }
  flush();
  return out;
}

function Ops({ ops }: { ops: Op[] }) {
  if (!ops.length) return <span className="muted">（无）</span>;
  return <>{ops.map((o, i) => (o.t === "same" ? <span key={i}>{o.s}</span> : o.t === "del" ? <del key={i}>{o.s}</del> : <ins key={i}>{o.s}</ins>))}</>;
}

// 请示里“改动前后”的对照：原来与改成按段对齐，删的字划线，加的字下划线；没改的段折叠
export function ChangeDiff({ change }: { change: AskChange }) {
  const [showSame, setShowSame] = useState(false);
  const list = blocks(change.before, change.after);
  const same = list.filter((b) => b.kind === "same").length;
  const isNew = !change.before;
  return (
    <div className="change">
      {change.subject && <div className="change-subject">{change.subject}</div>}
      <div className="change-head">
        <span>{isNew ? "" : "原来"}</span>
        <span>{isNew ? "新建" : "改成"}</span>
      </div>
      {list.map((b, i) =>
        b.kind === "same" ? (
          showSame ? (
            <div key={i} className="change-row same"><p>{b.text}</p><p>{b.text}</p></div>
          ) : null
        ) : (
          <div key={i} className="change-row">
            <p className="before">{isNew ? null : <Ops ops={b.before} />}</p>
            <p className="after"><Ops ops={b.after} /></p>
          </div>
        ),
      )}
      {same > 0 && (
        <button className="link change-more" onClick={() => setShowSame((v) => !v)}>
          {showSame ? "收起未改动的段落" : `还有 ${same} 段没有改动，展开看全文`}
        </button>
      )}
    </div>
  );
}
