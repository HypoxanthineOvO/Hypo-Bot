// 把各种 id 换成给人看的名字。名字一律来自后端（facets、overview、批次里的事件），查不到就返回空串，页面上不显示原始 id。
import { createContext, useContext } from "react";
import type { Architecture, Facet, FacetsResponse, OverviewResponse, TraceResponse, SendTarget } from "./types";
import { shortGroupName } from "./archModel";
import { OWNER_TIER } from "./words";

const toMap = (list?: Facet[]) => new Map((list ?? []).map((f) => [f.id, f.name]));

export type Names = ReturnType<typeof makeNames>;

export function makeNames(facets?: FacetsResponse | null, overview?: OverviewResponse | null, arch?: Architecture | null) {
  const nodes = toMap(facets?.nodes);
  const persons = toMap(facets?.persons);
  const categories = toMap(facets?.categories);
  const infoClasses = toMap(facets?.info_classes);
  const capabilities = toMap(facets?.capabilities);
  const places = toMap(facets?.places);
  const channels = toMap(facets?.channels);
  const modules = new Map((overview?.modules ?? []).map((m) => [m.id, m.name]));
  const groups = new Map((arch?.groups ?? []).map((g) => [g.id, shortGroupName(g.name)]));
  const moduleGroup = new Map<string, string>();
  for (const m of arch?.modules ?? []) {
    if (!modules.has(m.id)) modules.set(m.id, m.name);
    moduleGroup.set(m.id, m.group);
  }
  for (const a of overview?.adapters ?? []) if (!channels.has(a.id)) channels.set(a.id, a.name);

  const isCode = (id: string) => /^[A-Z]\d$/.test(id);

  // 筛选用的“部分”选项：按架构里的组排序，写成“组名 · 名字”
  const moduleOptions = (arch?.modules ?? []).map((m) => ({
    id: m.id,
    name: [groups.get(m.group), m.name].filter(Boolean).join(" · "),
  }));
  return {
    moduleOptions,
    node: (id?: string | null) => (id ? nodes.get(id) ?? (id === "core" ? "核心程序" : "") : ""),
    person: (id?: string | null) => (id ? persons.get(id) ?? "" : ""),
    category: (id?: string | null) => (id ? categories.get(id) ?? "" : ""),
    infoClass: (id?: string | null) => (id ? infoClasses.get(id) ?? "" : ""),
    channel: (id?: string | null) => (id ? channels.get(id) ?? "" : ""),
    module: (id: string) => modules.get(id) ?? (id === "core" ? "核心程序" : ""),
    // 模块所属的组：架构数据里有就用，没有时按编号首字母对上组
    groupOf(id: string): string {
      const g = moduleGroup.get(id) ?? (groups.has(id[0]) ? id[0] : "");
      return g;
    },
    groupName(gid: string): string {
      return groups.get(gid) ?? "";
    },
    // “辨事”下面的小字：“总机 · B2”
    moduleSub(id: string): string {
      const code = isCode(id) ? id : "";
      const g = groups.get(moduleGroup.get(id) ?? id[0] ?? "") ?? "";
      return [g, code].filter(Boolean).join(" · ");
    },
    // 一句话里提到模块：“辨事（总机）”
    moduleLabel(id: string): string {
      const n = modules.get(id) ?? (id === "core" ? "核心程序" : "");
      const g = groups.get(moduleGroup.get(id) ?? id[0] ?? "") ?? "";
      return n && g ? `${n}（${g}）` : n;
    },
    moduleCode: (id: string) => (isCode(id) ? id : ""),
    capability(id: string, trace?: TraceResponse, capId?: string) {
      const name = capabilities.get(id);
      if (name) return name;
      // 后端补上能力名之前，取这次调用在流水账里的人话描述
      const j = trace?.journal.find((e) => e.refs.cap_id === capId && e.module !== "D1");
      return j ? j.summary.replace(/^准备调用：/, "") : "";
    },
    place(placeKey?: string | null, trace?: TraceResponse) {
      if (!placeKey) return "";
      const name = places.get(placeKey);
      if (name) return name;
      const ev = trace?.events.find((e) => e.place && `${e.channel_id}:${e.place.id}` === placeKey);
      return ev?.place?.title ?? "";
    },
    target(t: SendTarget, trace?: TraceResponse): string {
      if ("place" in t) return this.place(t.place, trace) || "一个场所";
      if ("person_id" in t) return persons.get(t.person_id) || "一个人";
      const tier = OWNER_TIER[t.owner_tier] ?? "";
      return `你本人 · ${tier}${t.topic ? ` · ${t.topic}` : ""}`;
    },
  };
}

export const NamesContext = createContext<Names>(makeNames());
export const useNames = () => useContext(NamesContext);
