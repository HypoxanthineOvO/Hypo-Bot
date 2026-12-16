// 把架构接口的响应整理成页面用的结构。后端模型的字段名定下后只改这里。
import type { ArchColumn, ArchGroup, ArchKind, ArchLink, ArchModule, ArchRole, Architecture } from "./types";

// 与 hypo_agent/schema/architecture.py 的 ArchitectureResponse 对应
type RawModule = {
  id: string; name: string; description?: string; type: string; nature: string; program: string;
  config_driven: string; group_id: string; status: string; bug_count?: number; span?: number;
  health?: { processed: number; failures: number; ok: boolean; detail?: string; skipped?: number } | null;
  impl?: "real" | "fake" | "none"; impl_detail?: string;
};
type RawResponse = {
  title: string;
  groups: { id: string; name: string; note?: string; column: string; columns: number }[];
  modules: RawModule[];
  edges: { source: string; target: string; label?: string; path: string; bidirectional?: boolean }[];
  roles: { id: string; name: string; description?: string }[];
};

const KINDS: ArchKind[] = ["once", "sess", "code", "store", "ext"];

export function normalizeArchitecture(raw: unknown): Architecture {
  const r = raw as RawResponse;
  const groups: ArchGroup[] = (r.groups ?? []).map((g) => ({
    id: g.id, name: g.name, note: g.note ?? "", column: (g.column || "中") as ArchColumn, cols: g.columns || 4,
  }));
  const roles: ArchRole[] = (r.roles ?? []).map((x) => ({ id: x.id, name: x.name, note: x.description ?? "" }));
  const modules: ArchModule[] = (r.modules ?? []).map((m) => ({
    id: m.id,
    name: m.name,
    note: m.description ?? "",
    group: m.group_id,
    kind: (KINDS.includes(m.type as ArchKind) ? m.type : "code") as ArchKind,
    core: m.nature === "核心",
    configDriven: m.config_driven === "是",
    program: m.program,
    progress: m.status || "未开始",
    openBugs: m.bug_count ?? 0,
    processed: m.health ? m.health.processed : null,
    failures: m.health ? m.health.failures : null,
    skipped: m.health?.skipped ?? 0,
    ok: m.health ? m.health.ok : true,
    detail: m.health?.detail ?? "",
    fake: m.impl === "fake",
    impl: m.impl ?? "none",
    fakeDetail: m.impl_detail ?? "",
    span: m.span ?? 1,
  }));
  const links: ArchLink[] = (r.edges ?? []).map((l) => ({
    from: l.source, to: l.target, label: l.label ?? "", path: l.path, both: !!l.bidirectional,
  }));
  return { title: r.title ?? "", roles, groups, modules, links };
}

// 组名去掉括号里的补充说明：“总机（Router 快的一半）”→“总机”
export function shortGroupName(name: string): string {
  return name.replace(/[（(].*?[）)]/g, "").trim();
}
