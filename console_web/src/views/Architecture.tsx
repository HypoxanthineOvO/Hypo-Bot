import { useLayoutEffect, useRef, useState } from "react";
import { useNav } from "../hooks";
import { useNames } from "../names";
import { shortGroupName } from "../archModel";
import type { ArchGroup, ArchModule, Architecture, ComponentHealth, OverviewResponse } from "../types";
import { Notice, Section, Skeleton } from "../components/Bits";
import { Connectors, type Placed } from "../components/Connectors";
import { OUTCOME, timeFull } from "../words";

type Load<T> = { data: T | null; error: string | null; reload: () => void };

const IMPL_WORD: Record<string, string> = { real: "真实现", fake: "假实现", none: "未接入" };

export const KIND_WORD: Record<string, string> = {
  once: "模型判一次",
  sess: "模型会话",
  code: "代码",
  store: "存储",
  ext: "外部",
};
const PROGRESS: Record<string, { mark: string; word: string }> = {
  未开始: { mark: "○", word: "未开始" },
  进行中: { mark: "▶", word: "进行中" },
  完成: { mark: "✓", word: "完成" },
};

export function ArchitectureView({ arch, overview }: { arch: Load<Architecture>; overview: Load<OverviewResponse> }) {
  const a = arch.data;
  const ov = overview.data;
  if (arch.error && !a) return <div className="page"><Notice tone="bad" text={arch.error} action="重试" onAction={arch.reload} /></div>;
  if (!a) return <div className="page"><Skeleton rows={6} /></div>;

  return (
    <div className="page arch-page">
      <div className="page-head arch-head">
        <h2 className="page-title">架构</h2>
        {ov && <span className="page-sub">第 {ov.config_version} 版配置</span>}
        {ov && <Environment ov={ov} />}
      </div>
      <Board a={a} />
      <Legend />
      {ov && <SystemRecords ov={ov} />}
    </div>
  );
}

// 运行环境：只点名异常的；全部正常时收成一个可展开的“运行环境”
function Environment({ ov }: { ov: OverviewResponse }) {
  const [open, setOpen] = useState(false);
  const items: ComponentHealth[] = [ov.runtime, ...(ov.judge ? [ov.judge] : []), ...ov.adapters];
  const bad = items.filter((c) => !c.ok);
  return (
    <div className="env" aria-label="运行环境">
      <button className="link env-title" onClick={() => setOpen((v) => !v)} aria-expanded={open}>
        运行环境{bad.length ? "" : `（${items.length} 项）`} {open ? "▾" : "▸"}
      </button>
      {(open ? items : bad).map((c) => (
        <span key={c.id} className={`env-item${c.ok ? "" : " bad"}`} title={c.detail}>
          <span className="env-name">{c.name}</span>
          <span className="env-state">{c.ok ? "正常" : `异常：${c.detail}`}</span>
        </span>
      ))}
    </div>
  );
}

function Board({ a }: { a: Architecture }) {
  const board = useRef<HTMLDivElement>(null);
  const [placed, setPlaced] = useState<Placed | null>(null);
  const [stacked, setStacked] = useState(false);
  const [offsets, setOffsets] = useState<Record<string, number>>({});
  const center = a.groups.filter((g) => g.column === "中");
  const leftTop = a.groups.filter((g) => g.column === "左上");
  const leftBottom = a.groups.filter((g) => g.column === "左下");
  const right = a.groups.filter((g) => g.column === "右");
  const left = [...leftTop, ...leftBottom];

  // 量出各组、各块的位置：侧栏的组与它相连的中栏组顶部对齐；再交给连线层画线
  useLayoutEffect(() => {
    const el = board.current;
    if (!el) return;
    const measure = () => {
      const narrow = el.clientWidth < 1000;
      setStacked(narrow);
      const box = el.getBoundingClientRect();
      const rect = (id: string) => {
        const n = el.querySelector(`[data-node="${CSS.escape(id)}"]`) as HTMLElement | null;
        if (!n) return null;
        const r = n.getBoundingClientRect();
        return { x: r.left - box.left, y: r.top - box.top, w: r.width, h: r.height };
      };
      if (!narrow) {
        const next: Record<string, number> = {};
        for (const [colName, col] of [["left", left], ["right", right]] as const) {
          const colEl = el.querySelector(`.arch-${colName}`) as HTMLElement | null;
          if (!colEl) continue;
          const colY = colEl.getBoundingClientRect().top - box.top;
          let y = 0;
          for (const g of col) {
            // 与它相连的中栏组；没有连线的对齐中栏第一组
            const l = a.links.find((x) => groupOfId(a, x.from) === g.id && center.some((c) => c.id === groupOfId(a, x.to)))
              ?? a.links.find((x) => groupOfId(a, x.to) === g.id && center.some((c) => c.id === groupOfId(a, x.from)));
            const targetId = l ? (groupOfId(a, l.from) === g.id ? groupOfId(a, l.to) : groupOfId(a, l.from)) : center[0]?.id;
            const target = targetId ? rect(targetId) : null;
            const self = rect(g.id);
            const m = Math.max(0, (target ? target.y - colY : 0) - y);
            next[g.id] = Math.round(m);
            y += m + (self?.h ?? 0) + 24;
          }
        }
        if (Object.keys(next).some((k) => Math.abs((offsets[k] ?? 0) - next[k]) > 1)) {
          setOffsets(next);
          return;
        }
      }
      const ids = [...a.groups.map((g) => g.id), ...a.modules.map((m) => m.id), ...a.roles.map((r) => r.id)];
      const map: Placed["rects"] = {};
      for (const id of ids) {
        const r = rect(id);
        if (r) map[id] = r;
      }
      setPlaced({ rects: map, width: box.width, height: box.height });
    };
    measure();
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, [a, offsets]);

  const sideNotes = stacked ? linkNotes(a) : {};
  return (
    <div className={`arch-board${stacked ? " stacked" : ""}`} ref={board}>
      {placed && <Connectors a={a} placed={placed} stacked={stacked} />}
      <div className="arch-left">
        {left.map((g) => (
          <div key={g.id} style={{ marginTop: stacked ? 0 : offsets[g.id] ?? 0 }}>
            <Group g={g} a={a} note={sideNotes[g.id]} />
          </div>
        ))}
      </div>
      <div className="arch-center">
        {a.roles.length > 0 && (
          <div className="arch-roles">
            {a.roles.map((r) => (
              <div key={r.id} className="arch-role" data-node={r.id}>
                <div className="arch-role-name">{r.name}</div>
                {r.note && <div className="arch-role-note">{r.note}</div>}
              </div>
            ))}
          </div>
        )}
        {center.map((g) => (
          <Group key={g.id} g={g} a={a} note={sideNotes[g.id]} />
        ))}
      </div>
      <div className="arch-right">
        {right.map((g) => (
          <div key={g.id} style={{ marginTop: stacked ? 0 : offsets[g.id] ?? 0 }}>
            <Group g={g} a={a} note={sideNotes[g.id]} />
          </div>
        ))}
      </div>
    </div>
  );
}

function groupOfId(a: Architecture, id: string): string {
  return a.groups.find((g) => g.id === id)?.id ?? a.modules.find((m) => m.id === id)?.group ?? id;
}

// 窄窗口下不画绕行线，改在组标题旁写“来自 / 去往”
function linkNotes(a: Architecture): Record<string, string> {
  const name = (id: string) => {
    const g = a.groups.find((x) => x.id === id);
    if (g) return shortGroupName(g.name);
    const m = a.modules.find((x) => x.id === id);
    return m?.name ?? "";
  };
  const isModule = (id: string) => a.modules.some((m) => m.id === id);
  const groupOf = (id: string) => groupOfId(a, id);
  // 同一句话合并主语：“业务系统、别的机器与各部门双向往来”
  const notes: Record<string, Map<string, string[]>> = {};
  const add = (g: string, phrase: string, subject: string) => {
    const m = (notes[g] ??= new Map());
    const list = m.get(phrase) ?? [];
    if (subject && !list.includes(subject)) list.push(subject);
    m.set(phrase, list);
  };
  for (const l of a.links) {
    if (l.path === "向下" || l.path === "顶部") continue;
    const text = l.label ? `：${l.label}` : "";
    const subject = isModule(l.from) ? name(l.from) : "";
    add(groupOf(l.from), l.both ? `与${name(l.to)}双向往来${text}` : `去往${name(l.to)}${text}`, subject);
    if (!l.both) add(groupOf(l.to), `来自${name(l.from)}${text}`, "");
  }
  return Object.fromEntries(Object.entries(notes).map(([k, m]) => [k, [...m.entries()].map(([ph, subs]) => (subs.length ? `${subs.join("、")}${ph}` : ph)).join("；")]));
}

function Group({ g, a, note }: { g: ArchGroup; a: Architecture; note?: string }) {
  const mods = a.modules.filter((m) => m.group === g.id);
  return (
    <section className="arch-group" data-node={g.id} aria-label={shortGroupName(g.name)}>
      <header className="arch-group-head">
        <h3>{shortGroupName(g.name)}</h3>
        {g.note && <span className="arch-group-note">{g.note}</span>}
        {note && <span className="arch-group-link">{note}</span>}
      </header>
      <div className="arch-mods" style={{ ["--cols" as string]: g.cols }}>
        {mods.map((m) => (
          <ModuleCard key={m.id} m={m} />
        ))}
      </div>
    </section>
  );
}

function ModuleCard({ m }: { m: ArchModule }) {
  const { go } = useNav();
  const p = PROGRESS[m.progress] ?? { mark: "", word: m.progress };
  const idle = m.processed === 0;
  return (
    <button
      className={`arch-mod k-${m.kind}${m.core ? " core" : " plug"}${m.ok ? "" : " bad"}`}
      data-node={m.id}
      style={m.span && m.span > 1 ? { gridColumn: `span ${m.span}` } : undefined}
      onClick={() => go("traces", { module: m.id })}
      title={`看${m.name}的记录`}
    >
      <span className="mod-top">
        <span className="mod-name">{m.name}</span>
        <span className="mod-mark">
          <span className={`prog p-${p.word}`} aria-label={p.word} title={p.word}>{p.mark}</span>
          <span className="mod-code">{m.id}</span>
        </span>
      </span>
      <span className="mod-note">{m.note}</span>
      <span className="mod-kind">
        {KIND_WORD[m.kind]} · <span className={`impl i-${m.impl}`} title={m.fakeDetail || undefined}>{IMPL_WORD[m.impl]}</span>
      </span>
      <span className="mod-run" title={`近 24 小时${m.skipped ? `；跳过 ${m.skipped} 条（不计入处理量）` : ""}`}>
        {m.processed == null ? <span className="muted">没有运行数据</span> : idle ? <span className="muted">近 24 小时没有处理{m.skipped ? ` · 跳过 ${m.skipped}` : ""}</span> : (
          <span>处理 {m.processed}{m.failures ? <span className="bad-text"> · 失败 {m.failures}</span> : <span className="muted"> · 失败 0</span>}</span>
        )}
      </span>
      <span className={`mod-health${m.ok ? "" : " bad-text"}`}>
        {m.ok ? <span className="muted">运行正常</span> : `异常${m.detail ? `：${m.detail}` : ""}`}
      </span>
      {m.impl === "none" && m.fakeDetail && <span className="mod-detail muted">{m.fakeDetail}</span>}
      {m.openBugs > 0 && <span className="mod-bugs bad-text">{m.openBugs} 个未解决的问题</span>}
    </button>
  );
}

function Legend() {
  return (
    <div className="arch-legend" aria-label="图例">
      <span><span className="lg-box core" />实线：核心，坏了整体不能工作</span>
      <span><span className="lg-box plug" />虚线：可插拔，可以换、可以增减</span>
      <span><span className="prog p-未开始">○</span> 未开始</span>
      <span><span className="prog p-进行中">▶</span> 进行中</span>
      <span><span className="prog p-完成">✓</span> 完成</span>
    </div>
  );
}

function SystemRecords({ ov }: { ov: OverviewResponse }) {
  const names = useNames();
  const records = [...ov.system_journal].reverse();
  return (
    <Section title="系统记录" extra={records.length ? `最近 ${records.length} 条` : undefined}>
      {records.length === 0 ? (
        <p className="muted">还没有系统记录</p>
      ) : (
        <ol className="sys">
          {records.map((j) => (
            <li key={j.id} className={`sys-row o-${j.outcome}`}>
              <span className="sys-time">{timeFull(j.at)}</span>
              <span className="sys-mod">{names.module(j.module) || names.node(j.module)}</span>
              <span className="sys-sum">{j.summary}</span>
              <span className="sys-out">{j.outcome !== "ok" ? OUTCOME[j.outcome] : ""}</span>
            </li>
          ))}
        </ol>
      )}
    </Section>
  );
}
