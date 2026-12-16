// 按明细的 kind 决定一行写什么、点开看什么
import type { ReactNode } from "react";
import type { Names } from "../names";
import type { ActionScore, JournalEntry } from "../types";
import { CAP_STATUS, CLOSE_REASON, DECISION, DELIVERY_EXPECT, DELIVERY_STATUS, LEVEL, ROUTE_ACTION, SEND_STATUS, join, pct, stripDecision } from "../words";
import {
  showValue, CHECK_RESULT, LEVEL_SOURCE, Pairs, Plain, RECIPIENT_KIND, SOURCE, TOOL, TRANSPORT, demoMark, ent, isObj, judgeCells,
  labelNames, ms, num2, optionName, type Cell, type D, type StepView,
} from "./StepData";

const SEND_PHASE: Record<string, string> = {
  intent: "登记发送意图", attempt: "交给渠道", recover: "恢复后接着发", query_intent: "向渠道查询这条发过没有",
  query_result: "查询结果", result: "渠道的结果",
};
const ASK_PHASE: Record<string, string> = { created: "建立请示", notice: "通知你", answered: "收到答复", expired: "到期没有答复", closed: "请示关闭" };
const EFFECT: Record<string, string> = { read: "只读", write: "写入", act: "动作（花钱、发布等）" };
const GATE_MODE: Record<string, string> = { free: "不用请示", ask: "要请示你" };

// 关键参数、返回要点：取前几项能读懂的“名称 值”，内部编号和账号不取
const SHORT_KEY: Record<string, string> = {
  project: "项目", month: "月份", date: "日期", query: "查询", title: "标题", stage: "阶段", status: "状态",
  topic: "话题", text: "文字", name: "名称", amount: "金额", count: "数量", at: "时间", body: "正文",
};
function clip(v: string, n = 24) {
  const t = v.replace(/\s+/g, " ").trim();
  return t.length > n ? `${t.slice(0, n)}…` : t;
}
export function gist(v: unknown, names: Names, max = 2): string {
  if (v == null) return "";
  if (typeof v !== "object") return clip(showValue(v, names));
  if (Array.isArray(v)) {
    const files = (v as D[]).map((x) => (isObj(x) && typeof x.name === "string" ? x.name : "")).filter(Boolean);
    if (files.length) return files.join("、");
    return v.length ? `${v.length} 项` : "";
  }
  const o = v as D;
  if (Array.isArray(o.files)) return `文件 ${gist(o.files, names)}`;
  const parts: string[] = [];
  for (const [k, val] of Object.entries(o)) {
    if (parts.length >= max) break;
    if (/(^|_)(id|ids|hash|account|path|mime|size|labels|source_refs)$/.test(k)) continue;
    const label = /[\u4e00-\u9fff]/.test(k) ? k : SHORT_KEY[k];
    if (!label) continue;
    if (val == null || typeof val === "object") continue;
    const shown = k === "status" ? showValue(val, names, true) : showValue(val, names);
    if (shown) parts.push(`${label} ${clip(shown, 18)}`);
  }
  return parts.join("，");
}
function contentGist(content: unknown): string {
  if (!Array.isArray(content)) return "";
  const c = (content as D[])[0];
  if (!c) return "";
  return c.type === "file" ? `文件：${c.name ?? c.text ?? ""}` : `“${clip(String(c.text ?? ""), 20)}”`;
}
function targetName(t: D | undefined, names: Names): string {
  if (!t) return "";
  if (t.place) return names.place(t.place) || "一个场所";
  if (t.person_id) return names.person(t.person_id) || "一个人";
  if (t.owner_tier) return "你本人";
  return "";
}
function toolCells(d: D, names: Names): Cell[] {
  const a = isObj(d.arguments) ? d.arguments : {};
  const res = d.result;
  const cells: Cell[] = [{ value: TOOL[d.tool_name] ?? "调用工具", tone: "strong" }];
  switch (d.tool_name) {
    case "outbox.send":
      cells.push({ value: `发往 ${targetName(a.target, names)}` }, { value: contentGist(a.content) });
      if (isObj(res) && res.status) cells.push({ value: showValue(res.status, names, true), tone: "muted" });
      break;
    case "capability.call": {
      cells.push({ value: names.capability(String(a.capability_id ?? "")) || "能力" }, { value: gist(a.args, names) });
      if (isObj(res) && res.status) cells.push({ value: showValue(res.status, names, true), tone: "muted" });
      break;
    }
    case "archive.read": {
      const item = isObj(res) ? res.item ?? res : null;
      const data = isObj(item) ? (isObj(item.data) ? item.data : item) : null;
      const title = data ? data.title ?? (data.text ? `“${clip(String(data.text), 16)}”` : data.body ? clip(String(data.body), 16) : "") : "";
      cells.push({ value: title || (isObj(a) ? gist(a, names) : "") });
      break;
    }
    case "archive.search": {
      cells.push({ value: a.query ? `查询 ${clip(String(a.query), 16)}` : "" });
      const n = isObj(res) && Array.isArray(res.items) ? res.items.length : null;
      if (n != null) cells.push({ value: `${n} 条`, tone: "muted" });
      break;
    }
    case "archive.write":
      cells.push({ value: a.kind === "guide" ? "判断方式" : a.kind === "quote" ? "原话" : "" }, { value: isObj(a.data) ? a.data.title ?? clip(String(a.data.text ?? ""), 16) : "" });
      if (isObj(res) && res.status) cells.push({ value: showValue(res.status, names, true), tone: "muted" });
      break;
    default:
      cells.push({ value: gist(a, names) });
  }
  if (d.duplicate) cells.push({ value: "重复调用，沿用上次结果", tone: "muted" });
  return cells.filter((c) => c.value);
}

const ACTION_NAME: Record<string, string> = {
  notify_now: "马上提醒", follow_up: "等回复，没回就催", update_records: "更新资料",
  record_todo: "记待办或日程", record_idea: "记想法", save: "存起来", delegate: "交给助手办", just_read: "看过就行",
};

export function suggestedActions(actions: Record<string, ActionScore> | undefined): string {
  const labels = Object.entries(actions ?? {}).filter(([, x]) => x.suggested).map(([k]) => ACTION_NAME[k]).filter(Boolean);
  return labels.join("、") || "没有达到门槛的建议";
}

const err = (d: D) => (isObj(d.error) && typeof d.error.message === "string" ? d.error.message : "");

function JudgeBody({ d, names, skippedReason = "" }: { d: D; names: Names; skippedReason?: string }) {
  const scores: { option: string; p: number }[] = [...(d.scores ?? [])].sort((a, b) => b.p - a.p);
  const t = typeof d.threshold === "number" ? d.threshold : null;
  const rows: [string, ReactNode][] = [
    ["问题", d.question],
    ["采用情况", skippedReason],
    ["出错", err(d)],
    ["门槛", t != null ? `${pct(t)}（图中竖线）` : ""],
    ["服务把握", typeof d.provider_confidence === "number" ? pct(d.provider_confidence) : ""],
    ["模型", d.impl === "fake" ? "演示用的假判断器" : d.model ?? ""],
    ["耗时", ms(d.latency_ms)],
    ["输入", isObj(d.inputs) && Object.keys(d.inputs).length ? <Plain data={d.inputs} names={names} /> : ""],
  ];
  // 问题、概率条、其余各项共用一个两列网格：左列宽度固定，概率条单独占一行
  return (
    <dl className="kv">
      {rows.slice(0, 1).filter(([, v]) => v).map(([k, v]) => <div key={k} className="kv-row"><dt>{k}</dt><dd>{v}</dd></div>)}
      {scores.length > 0 && (
        <ol className="bars kv-full" aria-label="全部选项和概率">
          {scores.map((x) => (
            <li key={x.option} className={x.option === d.choice ? "on" : ""}>
              <span className="bar-name">{optionName(x.option, names)}</span>
              <span className="bar-track">
                <span className="bar-fill" style={{ width: `${Math.round(x.p * 100)}%` }} />
                {t != null && <span className="bar-th" style={{ left: `${Math.round(t * 100)}%` }} />}
              </span>
              <span className="bar-p">{pct(x.p)}</span>
            </li>
          ))}
        </ol>
      )}
      {rows.slice(1).filter(([, v]) => v).map(([k, v]) => <div key={k} className="kv-row"><dt>{k}</dt><dd>{v}</dd></div>)}
    </dl>
  );
}

const lv = (n: unknown) => (typeof n === "number" ? `${n}（${LEVEL[n] ?? ""}）` : "");
// 接收方等级怎么算出来的：把参与计算的数逐个列出
function calcText(c: D): string {
  const k = c.calculation ?? {};
  const inputs: string[] = [];
  if (k.place_level != null) inputs.push(`场所等级 ${lv(k.place_level)}`);
  if (k.speaker_level != null) inputs.push(`发言人等级 ${lv(k.speaker_level)}`);
  if (k.person_level != null) inputs.push(`个人等级 ${lv(k.person_level)}`);
  if (k.fixed_to_node) inputs.push("场所固定归这个部门");
  const scope = k.scope === "node" ? "按在该部门的等级算：" : k.scope === "global" ? "按全局等级算：" : "";
  const how = inputs.length > 1 ? `取较小得 ${lv(k.result)}` : `得 ${lv(k.result ?? c.recipient_level)}`;
  return `${scope}${inputs.join("、")}${inputs.length ? "，" : ""}${how}；需要 ${lv(c.required_level)}；${CHECK_RESULT[c.result] ?? ""}`;
}

function GateBody({ d, names }: { d: D; names: Names }) {
  const rec = d.recipient ?? null;
  const recName = rec ? (rec.kind === "owner" ? "你本人" : ent(rec.person) || ent(rec.place) || RECIPIENT_KIND[rec.kind] || "") : "";
  const cc = d.capability_check;
  return (
    <>
      <Pairs rows={[
        ["裁决", d.decision ? DECISION[d.decision] ?? "" : ""],
        ["理由", stripDecision(d.reason ?? "")],
        ["接收方", recName ? `${recName}${rec?.speaker ? `；发言人 ${ent(rec.speaker)}` : ""}` : ""],
        ["出错", err(d)],
      ]} />
      {cc && (
        <Pairs rows={[
          ["能力", ent(cc.capability)], ["效果", EFFECT[cc.effect] ?? ""], ["规定", GATE_MODE[cc.gate] ?? ""],
          ["参数在免请示范围内", cc.allow_matched == null ? "" : cc.allow_matched ? "是" : "否"],
          ["超出范围的参数", (cc.args_outside_allow ?? []).join("、")],
          ["演习", cc.dry_run ? "是，只记录不执行" : ""],
          ["你批准了", cc.owner_approved == null ? "" : cc.owner_approved ? "是" : "否"],
        ]} />
      )}
      {(d.checks ?? []).length > 0 && (
        <table className="mini">
          <thead><tr><th>信息类别</th><th>来源</th><th className="num">需要</th><th className="num">接收方</th><th>结果</th></tr></thead>
          <tbody>
            {d.checks.map((c: D, i: number) => {
              const src = (d.labels ?? []).find((l: D) => l.label?.info_class === c.label?.info_class && l.label?.node_id === c.label?.node_id);
              return (
                <tr key={i} className={c.result === "pass" ? "" : "bad"}>
                  <td>{c.label?.name}{c.label?.node_name ? `（${c.label.node_name}）` : ""}</td>
                  <td>{(src?.sources ?? []).map((s: string) => SOURCE[s] ?? (s === "capability_result" ? "能力返回" : "")).filter(Boolean).join("、")}</td>
                  <td className="num">{LEVEL[c.required_level] ?? c.required_level}</td>
                  <td className="num">{LEVEL[c.recipient_level] ?? c.recipient_level}</td>
                  <td>{CHECK_RESULT[c.result] ?? ""}{c.reviewed_relaxation ? "（经复查放宽）" : ""}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
      {!(d.checks ?? []).length && (d.labels ?? []).length > 0 && (
        <Pairs rows={[["信息类别", (d.labels as D[]).map((l) => `${l.label?.name ?? ""}（${(l.sources ?? []).map((s: string) => SOURCE[s] ?? (s === "capability_result" ? "能力返回" : "")).filter(Boolean).join("、")}）`).join("；")]]} />
      )}
      {(d.checks ?? []).length > 0 && (
        <div className="calc">
          {(d.checks as D[]).map((c, i) => (
            <p key={i}>{c.label?.name}：{calcText(c)}</p>
          ))}
        </div>
      )}
    </>
  );
}

const EVENT_KIND: Record<string, string> = { message: "渠道消息", timer: "定时到点", task_report: "执行者回报", system: "系统事件", member_joined: "新成员加入" };
const RECORD_TYPE: Record<string, string> = { quote: "原话", object: "对象卡片", guide: "判断方式", file: "附件" };
const DIGEST_PHASE: Record<string, string> = { deferred: "加入晚间汇总", approved: "合成晚间汇总", sent: "随晚间汇总发出" };
const timeHM = (iso: string) => { const t = new Date(iso); return isNaN(+t) ? "" : `${t.getMonth() + 1}月${t.getDate()}日 ${String(t.getHours()).padStart(2, "0")}:${String(t.getMinutes()).padStart(2, "0")}`; };
const textOf = (content: unknown) => (Array.isArray(content) ? (content as D[]).map((c) => (c.type === "file" ? `文件：${c.name ?? c.text ?? ""}` : c.text ?? "")).filter(Boolean).join("\n") : "");

// 渠道回执只有内部编号时写“渠道已确认”
function adapterText(resp: unknown, names: Names) {
  if (resp == null) return "";
  if (isObj(resp)) {
    // 后端给了一句给人看的结果就用它
    const human = [resp.note, resp.summary, resp.text, resp.message, resp.description].find((x) => typeof x === "string" && /[\u4e00-\u9fff]/.test(x));
    if (human) return human as string;
    const rest = Object.entries(resp).filter(([k]) => !/(^|_)(id|message_id)$/.test(k));
    if (!rest.length) return "渠道已确认";
    if (resp.state === "sent") return "渠道查到这条已经发过";
    if (resp.state === "not_seen") return "渠道没有收到过这条";
  }
  return <Plain data={resp} names={names} />;
}

function closeText(reason: string | null | undefined): string {
  if (!reason) return "还在攒";
  if (reason === "mention") return "后面来了一条提到助手的消息，这批先关闭";
  return `${CLOSE_REASON[reason] ?? ""}关闭`;
}

export type StepCtx = { place?: string };
export function describe(j: JournalEntry, summary: string, names: Names, ctx?: StepCtx): StepView {
  const d = (j.detail ?? {}) as D;
  const demo = demoMark(d);
  // 没有 kind 的几类记录：内容本身就是数据
  if (!d.kind) {
    if (j.action === "session_output" && typeof d.text === "string") return { cells: [{ value: `“${d.text}”`, tone: "quote" as Cell["tone"] }] };
    if (j.module === "E3" && d.status) {
      const tier = d.target?.topic ? `话题 ${d.target.topic}` : "";
      return {
        cells: ([{ value: DIGEST_PHASE[d.status] ?? summary, tone: "strong" }, { value: tier, tone: "muted" }] as Cell[]).filter((c) => c.value),
        body: <Pairs rows={[["话题", d.target?.topic ?? ""], ["内容", <div className="pre">{textOf(d.content)}</div>]]} />,
      };
    }
    if (j.module === "G1" && d.planned_at) return { cells: [{ value: summary, tone: "strong" }, { value: `计划时刻 ${timeHM(d.planned_at)}`, tone: "muted" }] };
  }
  if (d.kind === "session_output") {
    if (typeof d.text === "string" && d.text) return { cells: [{ value: `“${d.text}”`, tone: "quote" as Cell["tone"] }], demo };
    return { cells: [{ value: summary }], demo };
  }
  if (d.kind === "accept") {
    const cells: Cell[] = [{ value: d.ignored ? "收到，不处理" : `收到${EVENT_KIND[d.event_kind] ?? "事件"}`, tone: "strong" }];
    const where = [ent(d.channel), ent(d.place)].filter(Boolean).join(" · ");
    if (where) cells.push({ value: where });
    if (d.content_count) cells.push({ value: `${d.content_count} 段内容`, tone: "muted" });
    if (d.previous_level != null && d.new_level != null) cells.push({ value: `可见等级 ${LEVEL[d.previous_level] ?? d.previous_level} → ${LEVEL[d.new_level] ?? d.new_level}`, tone: "bad" });
    if (d.duplicate) cells.push({ value: "重复送达，已忽略", tone: "muted" });
    if (d.ignore_reason) cells.push({ value: d.ignore_reason, tone: "muted" });
    return { cells, demo };
  }
  if (d.kind === "archive_write") {
    return {
      cells: ([{ value: `记${RECORD_TYPE[d.record_type] ?? "档案"}`, tone: "strong" }, { value: d.title && d.title !== RECORD_TYPE[d.record_type] ? d.title : "" }, { value: d.text_summary ? `“${d.text_summary}”` : "" }] as Cell[]).filter((c) => c.value),
      demo,
    };
  }
  const failed = !!d.error;
  const failCells = (what: string): Cell[] => [{ value: `${what}没有完成`, tone: "bad" }, ...(err(d) ? [{ value: err(d), tone: "muted" as const }] : [])];
  switch (d.kind) {
    case "action_suggestions": {
      const actions = (d.actions ?? {}) as Record<string, ActionScore>;
      return { cells: [{ value: "助手建议的动作：只记录，未执行" }], body: <Pairs rows={[
        ["状态", "只记录，未执行"],
        ...Object.entries(actions).filter(([key]) => !!ACTION_NAME[key]).map(([key, x]): [string, ReactNode] => [
          ACTION_NAME[key], `${pct(x.probability)}（门槛 ${pct(x.threshold)}，${x.suggested ? "建议" : x.met ? "达到门槛，但不与其他动作并列" : "未达到"}）`,
        ]),
      ]} /> };
    }
    case "judge":
      if (j.outcome === "skipped") return { cells: [{ value: summary, tone: "muted" }], demo,
        body: <JudgeBody d={d} names={names} skippedReason={summary} /> };
      if (failed || !d.choice) return { cells: failCells("这次判断"), demo, body: <JudgeBody d={d} names={names} /> };
      return { cells: judgeCells(d, names, false), demo, body: <JudgeBody d={d} names={names} /> };
    case "route": {
      if (failed) return { cells: failCells("分流"), demo };
      const action = d.action === "core" ? "交核心程序" : ROUTE_ACTION[d.action] ?? "";
      const tgt = ent(d.target);
      // “交主任 主任”“交核心程序 核心程序”这类不重复写名字
      const dest = tgt && !action.includes(tgt) ? `${action} ${tgt}` : action || tgt;
      const binding = (d.checks ?? []).some((c: D) => /绑定/.test(c.name) && c.met);
      const cells: Cell[] = [{ value: dest, tone: "strong" }];
      if (binding && ctx?.place && tgt) cells.push({ value: `按场所固定绑定：${ctx.place}固定归${tgt}` });
      else if (binding) cells.push({ value: d.rule_text || "按场所固定绑定" });
      if (d.unjudged) cells.push({ value: "未经判断" });
      for (const c of d.checks ?? []) if (c.value != null && c.threshold != null && !/绑定/.test(c.name)) cells.push({ value: `${c.name} ${num2(c.value)} ${c.met ? "≥" : "<"} ${num2(c.threshold)}`, tone: c.met ? undefined : "muted" });
      if (d.rule_number != null) cells.push({ value: `第 ${d.rule_number} 条规则`, tone: "muted" });
      return {
        cells, demo,
        body: (
          <>
            {(d.checks ?? []).length > 0 && (
              <table className="mini">
                <thead><tr><th>依据</th><th className="num">把握</th><th className="num">门槛</th><th>结果</th></tr></thead>
                <tbody>
                  {d.checks.map((c: D, i: number) => (
                    <tr key={i}><td>{c.name}</td><td className="num">{num2(c.value)}</td><td className="num">{num2(c.threshold)}</td><td>{c.met == null ? "不适用" : c.met ? "满足" : "不满足"}</td></tr>
                  ))}
                </tbody>
              </table>
            )}
            {Array.isArray(d.rules) && d.rules.length > 0 ? (
              <ol className="rules" aria-label="全部分流规则">
                {(d.rules as D[]).map((x, i) => {
                  const n = x.number ?? x.rule_number ?? i + 1;
                  const hit = x.matched ?? x.hit ?? n === d.rule_number;
                  return <li key={i} className={hit ? "hit" : ""}>第 {n} 条：{x.text ?? x.rule_text ?? ""}{hit ? "（命中）" : ""}</li>;
                })}
              </ol>
            ) : (
              <Pairs rows={[["命中规则", d.rule_number != null ? `第 ${d.rule_number} 条：${d.rule_text}` : d.rule_text]]} />
            )}
            <Pairs rows={[["去向", dest]]} />
          </>
        ),
      };
    }
    case "lookup": {
      if (failed) return { cells: failCells("认人"), demo };
      const who = ent(d.person) || (d.is_owner ? "你本人" : "没认出");
      const lv = d.level != null ? `等级 ${LEVEL[d.level] ?? d.level}` : "";
      return {
        cells: [{ value: who, tone: "strong" }, { value: lv }, { value: LEVEL_SOURCE[d.level_source] ?? "", tone: "muted" }].filter((c) => c.value) as Cell[],
        demo,
        body: <Pairs rows={[
          ["渠道", ent(d.channel)], ["发言账号", d.account_display], ["认出是", who],
          ["等级", d.level != null ? `${LEVEL[d.level] ?? d.level}（${LEVEL_SOURCE[d.level_source] ?? ""}${d.relation_node ? `：${ent(d.relation_node)}` : ""}）` : ""],
          ["你确认过", d.confirmed_by_owner == null ? "" : d.confirmed_by_owner ? "是" : "否，按公开对待"],
        ]} />,
      };
    }
    case "batch": {
      if (failed) return { cells: failCells("成批"), demo };
      const r = d.rhythm;
      return {
        cells: [{ value: d.event_count != null ? `${d.event_count} 条` : "", tone: "strong" }, { value: closeText(d.close_reason), tone: "muted" }, { value: d.backfill ? "断线补收" : "", tone: "muted" }].filter((c) => c.value) as Cell[],
        demo,
        body: r ? <Pairs rows={[
          ["条数", d.event_count != null ? `${d.event_count}` : ""], ["关闭原因", d.close_reason ? closeText(d.close_reason) : ""],
          ["攒消息的窗口", `${r.window_s} 秒`], ["最多几条", `${r.max_size}`], ["最长等", `${r.max_wait_s} 秒`],
          ["冷却", `${r.cooldown_s} 秒${r.cooldown_applied ? "（这次用上了）" : ""}`],
          ["断线补收", d.backfill ? `是，最多晚到 ${Math.round(d.backfill_max_lag_s ?? 0)} 秒；按原发时间间隔 ${d.backfill_gap_s ?? ""} 秒切批，只记录不马上提醒` : ""],
        ]} /> : undefined,
      };
    }
    case "deliver":
      if (failed) return { cells: failCells("派送"), demo };
      return {
        cells: ([{ value: join("交给", ent(d.node)), tone: "strong" }, { value: DELIVERY_EXPECT[d.expect] ?? "" }, { value: d.queued_ms != null ? `排队 ${ms(d.queued_ms)}` : "", tone: "muted" }, { value: DELIVERY_STATUS[d.status] ?? "", tone: "muted" }] as Cell[]).filter((c) => c.value),
        demo,
      };
    case "tool_call": {
      const tool = TOOL[d.tool_name] ?? "调用工具";
      const cells: Cell[] = failed ? [{ value: tool, tone: "strong" }, ...failCells("")] : toolCells(d, names);
      return {
        cells, demo,
        body: <Pairs rows={[["工具", tool], ["参数", <Plain data={d.arguments} names={names} />], ["返回", d.result == null ? "" : <Plain data={d.result} names={names} />], ["出错", err(d)], ["耗时", ms(d.latency_ms)]]} />,
      };
    }
    case "capability": {
      const cells: Cell[] = [{ value: ent(d.capability) || "能力调用", tone: "strong" }];
      const argGist = gist(d.arguments, names);
      if (argGist) cells.push({ value: argGist });
      if (failed) cells.push(...failCells(""));
      else {
        const rg = typeof d.result_summary === "string" ? d.result_summary : "";
        if (rg) cells.push({ value: `返回：${rg}` });
        else if (CAP_STATUS[d.status]) cells.push({ value: CAP_STATUS[d.status], tone: "muted" });
        if (d.status === "ok" && labelNames(d.labels)) cells.push({ value: `带回 ${labelNames(d.labels)}`, tone: "muted" });
      }
      return {
        cells: cells.filter((c) => c.value), demo,
        body: <Pairs rows={[
          ["能力", ent(d.capability)], ["参数", <Plain data={d.arguments} names={names} />],
          ["返回要点", d.result_summary == null ? "" : <Plain data={d.result_summary} names={names} />],
          ["完整返回", d.result == null ? "" : <Plain data={d.result} names={names} />],
          [d.status === "ok" ? "带回的信息类别" : "会带回的信息类别", labelNames(d.labels)], ["数据来源", d.transport === "fixture" ? "" : TRANSPORT[d.transport] ?? ""], ["出错", err(d)],
        ]} />,
      };
    }
    case "gate": {
      if (failed && !d.decision) return { cells: failCells("检查"), demo, body: <GateBody d={d} names={names} /> };
      const cells: Cell[] = [{ value: DECISION[d.decision] ?? "检查", tone: d.decision === "allow" ? "strong" : "bad" }];
      const rec = d.recipient;
      if (rec) {
        const recName = rec.kind === "owner" ? "你本人" : ent(rec.person) || ent(rec.place) || RECIPIENT_KIND[rec.kind] || "";
        const level = d.checks?.[0]?.calculation?.result;
        if (recName) cells.push({ value: `接收方 ${recName}${level != null ? `（${LEVEL[level] ?? level}）` : ""}` });
      }
      if (d.capability_check) cells.push({ value: `能力 ${ent(d.capability_check.capability)}` });
      const notPass = (d.checks ?? []).filter((c: D) => c.result !== "pass");
      if (notPass.length && d.decision === "allow") {
        // 规则没通过、你本人同意后放行：规则的结果和特批分开写
        const why = [...new Set(notPass.map((c: D) => CHECK_RESULT[c.result] ?? ""))].filter(Boolean).join("、");
        return { cells: [{ value: `按规则：${why}` }, { value: "你本人同意，这次放行", tone: "strong" }], demo, body: <GateBody d={d} names={names} /> };
      }
      if (notPass.length) cells.push({ value: `没通过 ${notPass.map((c: D) => c.label?.name).filter(Boolean).join("、")}`, tone: "bad" });
      return { cells, demo, body: <GateBody d={d} names={names} /> };
    }
    case "send": {
      const where = [ent(d.channel), ent(d.place)].filter(Boolean).join(" · ");
      const cells: Cell[] = [{ value: SEND_PHASE[d.phase] ?? "发送", tone: "strong" }, { value: where }];
      if (failed) cells.push(...failCells(""));
      else {
        if (d.topic) cells.push({ value: `话题 ${d.topic}` });
        cells.push({ value: `第 ${d.attempt} 次`, tone: "muted" }, { value: SEND_STATUS[d.status] ?? "", tone: "muted" });
      }
      return {
        cells: cells.filter((c) => c.value), demo,
        body: <Pairs rows={[
          ["发往", where], ["话题", d.topic ?? ""],
          ["内容", (d.content ?? []).length ? (d.content as D[]).map((c, i) => <div key={i}>{c.type === "file" ? `文件：${c.name ?? c.text ?? ""}` : c.text}</div>) : ""],
          ["渠道的返回", adapterText(d.adapter_response, names)],
          ["尝试", `第 ${d.round} 轮第 ${d.round_attempt ?? d.attempt} 次`], ["出错", err(d)],
        ]} />,
      };
    }
    case "ask":
      return {
        cells: ([
          { value: ASK_PHASE[d.phase] ?? "请示", tone: "strong" }, { value: `#${d.code}` },
          { value: d.blocks?.name ? `卡住 ${d.blocks.name}` : "", tone: "muted" },
          { value: d.answer ? `你选了 ${d.answer.choice}` : "" },
          { value: d.close_reason ?? "", tone: "muted" },
        ] as Cell[]).filter((c) => c.value),
        demo,
        body: <Pairs rows={[
          ["请示", d.question], ["谁", d.context?.who], ["在哪", d.context?.where], ["原话", d.context?.quote],
          ["助手的判断", d.context?.guess], ["选项", (d.options ?? []).join(" / ")], ["卡住的动作", d.blocks?.name ?? ""],
          ["答复", d.answer ? `${d.answer.choice}${d.answer.note ? `（${d.answer.note}）` : ""}` : ""],
          ["关闭原因", d.close_reason ?? ""],
        ]} />,
      };
  }
  return { cells: [{ value: summary }], demo };
}
