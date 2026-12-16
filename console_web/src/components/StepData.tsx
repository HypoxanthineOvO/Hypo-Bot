// 经过里每一步“摆出来的数据”：一行的结论性数字，和点开后的全部明细。
// 明细按 hypo_agent/schema/journal_details.py 的结构（detail.kind 选渲染方式）；
// 旧记录没有结构化明细时，一行显示后端摘要，不能点开。
import type { ReactNode } from "react";
import type { Names } from "../names";
import { pct } from "../words";

export type Cell = { label?: string; value: string; tone?: "bad" | "muted" | "strong" | "quote" };
export type StepView = { cells: Cell[]; demo?: string; body?: ReactNode };

export type D = Record<string, any>;
export const isObj = (v: unknown): v is D => !!v && typeof v === "object" && !Array.isArray(v);
export const ent = (e: { name?: string } | null | undefined) => (e?.name ? e.name : "");
export const ms = (v: unknown) => (typeof v === "number" ? (v >= 1000 ? `${(v / 1000).toFixed(1)} 秒` : `${Math.round(v)} 毫秒`) : "");
export const num2 = (v: unknown) => (typeof v === "number" ? v.toFixed(2) : "—");

// 判断问题的短名，用在辨事几问合成一行时每段的标签
export const QUESTION_SHORT: Record<string, string> = {
  matter: "类型", about_owner: "和你有关", needs_action: "需要处理", urgent: "紧急", owner_node: "归属", gate_review: "复查",
};
export const SOURCE: Record<string, string> = {
  node_default: "部门默认", delivery_read: "这次读到", session_seen: "早先读过", attachment: "附件",
  session_extra: "会话追加", origin_request: "原申请",
};
export const CHECK_RESULT: Record<string, string> = { pass: "通过", insufficient: "等级不够", never: "一律不行" };
export const RECIPIENT_KIND: Record<string, string> = { owner: "你本人", person: "个人", group: "群", unknown: "不明" };
export const LEVEL_SOURCE: Record<string, string> = { global: "全局等级", relation: "在该部门的等级", owner: "你本人", unknown: "没登记，按公开" };
export const TRANSPORT: Record<string, string> = { fixture: "样例数据", http: "真实接入", mcp: "真实接入" };
// 会话可用的工具（接口文档 3.3）
export const TOOL: Record<string, string> = {
  "archive.search": "查档案", "archive.read": "读档案", "archive.write": "记档案",
  "capability.list": "查有哪些能力", "capability.call": "调用能力", "outbox.send": "提交发送申请",
  "ask.owner": "请示你", "ask.answer": "记下你的答复", "task.open": "登记任务", "task.update": "更新任务",
  "task.close": "结束任务", "route.handoff": "转交", "worker.spawn": "派员工", "node.propose": "提议改组织",
  "people.propose": "提议改花名册",
};
// 自由结构里常见的英文键
const KEY: Record<string, string> = {
  target: "发往", place: "场所", content: "内容", text: "文字", type: "类型", reason: "理由", status: "状态",
  query: "查询", title: "标题", body: "正文", project: "项目", month: "月份", date: "日期", time: "时间",
  kind: "种类", person_id: "人", node_id: "部门", topic: "话题", owner_tier: "通知档", data: "数据", labels: "信息类别",
  name: "名称", files: "文件", file: "文件", stage: "阶段", at: "时间", count: "数量", amount: "金额", items: "条目",
  info_class: "信息类别", deferrable: "可以留到晚间", extra_labels: "追加的信息类别",
};
const VALUE: Record<string, string> = {
  received: "已提交", relayed: "转给发言人", blocked: "被拦下", waiting_ask: "等你答复", deferred: "留到晚间",
  approved: "已放行", sending: "发送中", sent: "已发出", failed: "失败", unknown: "结果不明", dry_run: "演习未发",
  running: "执行中", ok: "完成", denied: "被拒绝", important: "重要", nightly: "晚间汇总", info: "信息",
  say: "消息", notify_owner: "通知", none: "都不是",
};

// 演示数据的来源：假判断器、样例数据、假会话、模拟渠道；真实的不标
export function demoSource(d: unknown): string | undefined {
  if (!isObj(d)) return undefined;
  if (d.kind === "judge" && d.impl === "fake" && d.choice) return "假判断器";
  if (d.kind === "capability" && d.transport === "fixture") return "样例数据";
  if (d.kind === "session_output" && d.impl === "fake") return "假会话";
  if (d.kind === "send" && d.channel_kind === "simulated") return "模拟渠道";
  if (d.kind === "accept" && d.channel_kind === "simulated") return "模拟渠道";
  if (d.kind === "tool_call" && d.caller_impl === "fake") return "假会话";
  return undefined;
}
export function demoMark(d: unknown): string | undefined {
  return demoSource(d) ? "演示数据" : undefined;
}
export function demoWhy(d: D): string {
  return `来源：${demoSource(d) ?? ""}`;
}

// 判断的选项：类别 id、部门 id 换成名字
export function optionName(o: string, names: Names): string {
  const n = names.category(o) || names.node(o) || VALUE[o];
  if (n) return n;
  // 名字还没取到（或后端没给）时不显示英文枚举词
  return /^[a-z][a-z_]*$/.test(o) || /^(nd|ps)_/.test(o) ? "（未命名的选项）" : o;
}

// 合并行里每一问一段；“类型”这一问带上次选，看得出差距
export function judgeCompact(d: D, names: Names): Cell {
  const scores: { option: string; p: number }[] = [...(d.scores ?? [])].sort((a, b) => b.p - a.p);
  const choice = String(d.choice ?? "");
  const p = scores.find((s) => s.option === choice)?.p ?? d.confidence;
  const second = scores.find((s) => s.option !== choice);
  const withSecond = d.question_id === "matter" && second && second.p > 0;
  return {
    label: QUESTION_SHORT[d.question_id] ?? d.question,
    value: `${optionName(choice, names)}${typeof p === "number" ? ` ${pct(p)}` : ""}${withSecond ? `（次选 ${optionName(second.option, names)} ${pct(second.p)}）` : ""}`,
    tone: "strong",
  };
}

export function judgeCells(d: D, names: Names, withLabel: boolean): Cell[] {
  const scores: { option: string; p: number }[] = [...(d.scores ?? [])].sort((a, b) => b.p - a.p);
  const choice = String(d.choice ?? "");
  const top = scores.find((s) => s.option === choice);
  const p = top?.p ?? d.confidence;
  const second = scores.find((s) => s.option !== choice);
  const label = withLabel ? QUESTION_SHORT[d.question_id] ?? d.question : undefined;
  const cells: Cell[] = [{ label, value: `${optionName(choice, names)}${typeof p === "number" ? ` ${pct(p)}` : ""}`, tone: "strong" }];
  if (second && second.p > 0) cells.push({ value: `次选 ${optionName(second.option, names)} ${pct(second.p)}`, tone: "muted" });
  if (typeof d.threshold === "number" && typeof p === "number" && p < d.threshold) cells.push({ value: `低于门槛 ${pct(d.threshold)}`, tone: "bad" });
  return cells;
}

export function Pairs({ rows }: { rows: [string, ReactNode][] }) {
  const shown = rows.filter(([, v]) => {
    if (v === null || v === undefined || v === "" || (Array.isArray(v) && !v.length)) return false;
    // 参数、返回这类自由结构为空时整行不显示
    const el = v as { props?: { data?: unknown } };
    if (el && typeof el === "object" && "props" in el && el.props && "data" in el.props && isEmpty(el.props.data)) return false;
    return true;
  });
  return (
    <dl className="kv">
      {shown.map(([k, v]) => (
        <div key={k} className="kv-row">
          <dt>{k}</dt>
          <dd>{v}</dd>
        </div>
      ))}
    </dl>
  );
}

// 参数、返回这类自由结构：中文键照写，常见英文键翻译，其余英文键只显示值；内部编号、账号、哈希不显示
// 结构化数据原样展开：每个字段都写“字段名：值”，字段名常见的译成中文、其余照原样；
// 嵌套的缩进显示。内部编号（批次、发送申请等）只写“内部编号”，部门和人换成名字。
export function Plain({ data, names }: { data: unknown; names: Names }) {
  if (Array.isArray(data)) {
    if (!data.length) return <span className="muted">（空）</span>;
    return <div className="plain">{data.map((x, i) => <div key={i} className="plain-item"><Plain data={x} names={names} /></div>)}</div>;
  }
  if (!isObj(data)) return <>{rawValue(data, names)}</>;
  const rows = Object.entries(data);
  if (!rows.length) return <span className="muted">（空）</span>;
  return (
    <div className="plain">
      {rows.map(([k, v]) => {
        const label = /[\u4e00-\u9fff]/.test(k) ? k : KEY[k] ?? k;
        const nested = isObj(v) || Array.isArray(v);
        return (
          <div key={k}>
            <span className="plain-k">{label}：</span>
            {nested ? <div className="plain-in"><Plain data={v} names={names} /></div> : rawValue(v, names, ENUM_KEYS.has(k))}
          </div>
        );
      })}
    </div>
  );
}

function rawValue(v: unknown, names: Names, isEnum = false): string {
  if (v === null || v === undefined || v === "") return "（空）";
  if (typeof v === "boolean") return v ? "是" : "否";
  if (typeof v === "number") return String(v);
  const s = String(v);
  if (/^(evt|bat|snd|dlv|ask|cap|tsk|jr|qt|fil|obj)_/.test(s)) return "内部编号";
  if (/^(nd|ps)_/.test(s)) return names.node(s) || names.person(s) || "内部编号";
  if (isEnum && VALUE[s]) return VALUE[s];
  return s;
}

// 这些键的值是枚举词：认识的翻译，不认识的不显示；其余键的值是数据本身，照原样显示
const ENUM_KEYS = new Set(["status", "kind", "type", "phase", "owner_tier", "expect", "decision", "action"]);
export function isEmpty(v: unknown): boolean {
  if (v === null || v === undefined || v === "") return true;
  if (Array.isArray(v)) return v.every(isEmpty);
  if (isObj(v)) return Object.values(v).every(isEmpty);
  return false;
}

export function showValue(v: unknown, names: Names, isEnum = false): string {
  if (typeof v === "boolean") return v ? "是" : "否";
  if (typeof v === "number") return String(v);
  const s = String(v ?? "");
  if (/^(evt|bat|snd|dlv|ask|cap|tsk|jr|qt|fil|obj)_/.test(s)) return "";
  if (/^(nd|ps)_/.test(s)) return names.node(s) || names.person(s);
  if (VALUE[s]) return VALUE[s];
  if (isEnum && /^[a-z][a-z_.]*$/.test(s)) return names.category(s) || "";
  return s;
}

export function labelNames(list: D[] | undefined): string {
  return (list ?? []).map((l) => l?.name || "").filter(Boolean).join("、");
}
