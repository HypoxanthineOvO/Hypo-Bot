import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api";
import { useLive, useLoad, useNav, useReset } from "../hooks";
import { useNames } from "../names";
import type { BatchResult, FacetsResponse, TraceSummary } from "../types";
import { RESULT_ORDER, RESULT_WORD, join, timeShort } from "../words";
import { DetailPane } from "./Detail";
import { ComposePane } from "./Compose";
import { Notice, Skeleton } from "../components/Bits";

const PAGE = 100;

type Filters = { category: string; module: string; node: string; person: string; result: string };
const KEYS: (keyof Filters)[] = ["category", "module", "node", "person", "result"];

export type Row = {
  id: string;
  at: string;
  result?: BatchResult;
  who: string;
  where: string;
  text: string;
  category: string;
  node: string;
  stage: string;
};

export function TracesView({ facets }: { facets: FacetsResponse | null }) {
  const { route, go } = useNav();
  const names = useNames();
  const p = route.params;
  const filters: Filters = { category: p.get("category") ?? "", module: p.get("module") ?? "", node: p.get("node") ?? "", person: p.get("person") ?? "", result: p.get("result") ?? "" };
  const selected = p.get("bat") ?? "";
  const compose = p.get("compose") ?? "";
  const facetKey = JSON.stringify(KEYS.map((k) => filters[k]));
  const [page, setPage] = useState<{ facetKey: string; before: string } | null>(null);
  const before = page?.facetKey === facetKey ? page.before : undefined;
  const key = JSON.stringify([facetKey, before]);
  const list = useLoad(async (signal) => ({
    ...await api.traces({ ...filters, before, limit: PAGE }, signal),
    key,
  }), [key]);
  const current = list.data?.key === key ? list.data : null;
  const filtering = !current && !list.error;
  const [fresh, setFresh] = useState<Set<string>>(new Set());
  const known = useRef<Set<string> | null>(null);

  const setParams = useCallback(
    (patch: Record<string, string | undefined>) => {
      if (KEYS.some((name) => name in patch)) setPage(null);
      const next: Record<string, string | undefined> = {};
      p.forEach((v, k) => (next[k] = v));
      go("traces", { ...next, ...patch });
    },
    [p, go],
  );

  // 记下已知批次，后来出现的标“新”
  useEffect(() => {
    if (before || !current) return;
    const ids = current.items.map((i) => i.batch.id);
    if (known.current === null) {
      known.current = new Set(ids);
      return;
    }
    const added = ids.filter((id) => !known.current!.has(id));
    if (added.length) {
      added.forEach((id) => known.current!.add(id));
      setFresh((s) => new Set([...s, ...added]));
    }
  }, [before, current]);

  useReset(() => {
    setPage(null);
    list.setData(null);
    known.current = null;
    setFresh(new Set());
    if (!before) list.reload();
  });

  useLive((entries) => {
    if (!before && entries.some((entry) => entry.trace_id !== "system")) list.reload();
  });

  const shown = useMemo(() => (current?.items ?? []).map((it) => toRow(it, names)), [current, names]);
  const firstId = shown[0]?.id;
  const containsSelected = shown.some((row) => row.id === selected);
  useEffect(() => {
    if (compose || selected || !firstId) return;
    const next = new URLSearchParams(p);
    next.set("bat", firstId);
    history.replaceState(null, "", `#/traces?${next}`);
    window.dispatchEvent(new HashChangeEvent("hashchange"));
  }, [compose, selected, firstId, p]);
  const nextBefore = current?.next_before;
  const selectedItem = current?.items.find((item) => item.batch.id === selected);
  const active = KEYS.filter((k) => filters[k]);

  return (
    <div className="traces">
      <FilterBar
        facets={facets}
        filters={filters}
        count={current ? shown.length : null}
        filtering={filtering}
        more={!!current?.next_before}
        onChange={(k, v) => setParams({ [k]: v || undefined, bat: undefined })}
        onClear={() => setParams({ category: undefined, module: undefined, node: undefined, person: undefined, result: undefined, bat: undefined })}
        anyActive={active.length > 0}
      />
      <div className="split">
        <section className="list" aria-label="批次列表" aria-busy={filtering}>
          {filtering ? (
            <Skeleton rows={6} />
          ) : list.error && !current ? (
            <Notice tone="bad" text={list.error} action="重试" onAction={list.reload} />
          ) : shown.length === 0 ? (
            active.length ? (
              <Notice text="没有符合这些条件的批次" action="清空条件" onAction={() => setParams({ category: undefined, module: undefined, node: undefined, person: undefined, result: undefined })} />
            ) : (
              <Notice text="还没有消息" action="发一条消息" onAction={() => setParams({ compose: "sim" })} />
            )
          ) : (
            <ol className="rows">
              {list.error && <li className="row-error"><Notice tone="bad" text={list.error} action="重试" onAction={list.reload} /></li>}
              {shown.map((r) => (
                <TraceRow
                  key={r.id}
                  row={r}
                  fresh={fresh.has(r.id)}
                  selected={r.id === selected && !compose}
                  onOpen={() => {
                    setFresh((s) => { const n = new Set(s); n.delete(r.id); return n; });
                    setParams({ bat: r.id, compose: undefined });
                  }}
                />
              ))}
            </ol>
          )}
          {(before || nextBefore) && <nav className="trace-pages" aria-label="批次分页">
            {before && <button className="link" onClick={() => setPage(null)}>返回最新</button>}
            {nextBefore && <button className="link" onClick={() => setPage({ facetKey, before: nextBefore })}>查看更早批次</button>}
          </nav>}
        </section>
        <section className="pane" aria-label={compose ? "发消息" : "批次详情"}>
          {compose ? (
            <ComposePane mode={compose} onMode={(m) => setParams({ compose: m })} onOpen={(id) => setParams({ bat: id, compose: undefined })} onClose={() => setParams({ compose: undefined })} />
          ) : selected ? (
            <DetailPane id={selected} result={selectedItem?.result || undefined} title={selectedItem?.first_text || undefined} categoryName={selectedItem?.category_name || undefined} />
          ) : filtering ? null : shown.length > 0 ? (
            <div className="pane-empty">从左侧选一批查看经过</div>
          ) : null}
        </section>
      </div>
    </div>
  );
}

// 列表第三行的类别：暂未判断、系统内部这类没有信息量的不写；未经判断照写
function rowCategory(it: TraceSummary, names: ReturnType<typeof useNames>): string {
  const b = it.batch;
  const name = it.category_name || (b.tags ? names.category(b.tags.matter.category) : "");
  if (!name) return "";
  if (name === names.category("unknown") || name === names.category("internal")) return "";
  return name;
}

function toRow(it: TraceSummary, names: ReturnType<typeof useNames>): Row {
  const b = it.batch;
  const text = it.first_text || "";
  const who = it.person_names?.join("、") || it.person_ids.map(names.person).filter(Boolean).join("、");
  const where = it.place_name || "";
  const nodeId = b.tags?.route.node_id ?? it.node_ids[0];
  const result = it.result || undefined;
  const steps = [...(it.steps ?? [])].reverse();
  const failed = steps.find((s) => s.outcome === "failed" && s.action === "judge")?.module
    ?? steps.find((s) => s.outcome === "failed")?.module;
  const stage = result === "waiting_judge" ? (failed ?? b.stage ?? "") : result === "in_progress" ? b.stage ?? "" : "";
  return {
    id: b.id,
    at: b.opened_at,
    result,
    who,
    where,
    text,
    // 没判断过的批次不写类别，只写去向
    category: rowCategory(it, names),
    node: it.node_names?.[0] || names.node(nodeId),
    stage,
  };
}

function TraceRow({ row, selected, fresh, onOpen }: { row: Row; selected: boolean; fresh: boolean; onOpen: () => void }) {
  const names = useNames();
  const stageName = row.stage ? (row.result === "waiting_judge" ? `${names.module(row.stage)}没有完成，已暂缓` : `做到${names.moduleLabel(row.stage) || names.module(row.stage)}`) : "";
  return (
    <li>
      <button className={`row${selected ? " sel" : ""}`} aria-current={selected ? "true" : undefined} onClick={onOpen}>
        <span className="row-time">{timeShort(row.at)}</span>
        <span className={`row-result r-${row.result ?? "none"}`}>{row.result ? RESULT_WORD[row.result] : "…"}</span>
        <span className="row-who">
          {row.who}
          {row.where && <span className="row-where">{row.who ? " · " : ""}{row.where}</span>}
          {fresh && <span className="new">新</span>}
        </span>
        <span className="row-text" title={row.text}>{row.text}</span>
        <span className="row-meta">
          {row.category ? [row.category, row.node].filter(Boolean).join(" → ") : row.node ? join("交给", row.node) : ""}
          {stageName && <span className="row-stage">{row.category || row.node ? " · " : ""}{stageName}</span>}
        </span>
      </button>
    </li>
  );
}

function moduleOpts(list: { id: string; name: string }[], names: ReturnType<typeof useNames>) {
  // 后端给的模块名前面加上组名，便于在下拉里分辨
  return list.map((m) => ({ id: m.id, name: [names.groupName(names.groupOf(m.id)), m.name].filter(Boolean).join(" · ") }));
}

function FilterBar(props: {
  facets: FacetsResponse | null;
  filters: Filters;
  count: number | null;
  filtering?: boolean;
  more: boolean;
  anyActive: boolean;
  onChange: (k: keyof Filters, v: string) => void;
  onClear: () => void;
}) {
  const { facets, filters } = props;
  const names = useNames();
  const results = facets?.results?.length
    ? facets.results
    : RESULT_ORDER.map((id) => ({ id, name: RESULT_WORD[id] }));
  const groups: { key: keyof Filters; label: string; options: { id: string; name: string }[] }[] = [
    { key: "category", label: "类别", options: facets?.categories ?? [] },
    { key: "module", label: "部分", options: facets?.modules?.length ? moduleOpts(facets.modules, names) : names.moduleOptions },
    { key: "node", label: "节点", options: facets?.nodes ?? [] },
    { key: "person", label: "人", options: facets?.persons ?? [] },
    { key: "result", label: "结果", options: results },
  ];
  return (
    <div className="filters" role="search">
      {groups.map((g) => (
        <label key={g.key} className={`filter${filters[g.key] ? " set" : ""}`}>
          <span className="filter-label">{g.label}</span>
          <select value={filters[g.key]} onChange={(e) => props.onChange(g.key, e.target.value)}>
            <option value="">全部</option>
            {g.options.map((o) => (
              <option key={o.id} value={o.id}>{o.name}</option>
            ))}
          </select>
        </label>
      ))}
      <div className="filter-count" aria-live="polite">
        {props.filtering ? <span>正在筛选…</span> : props.count !== null && <span>{props.count}{props.more ? "+" : ""} 批</span>}
        {props.anyActive && <button className="link" onClick={props.onClear}>清空条件</button>}
      </div>
    </div>
  );
}
