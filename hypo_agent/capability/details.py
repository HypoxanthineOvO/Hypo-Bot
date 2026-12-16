"""能力明细同时保留要点摘要和限长的结构化返回，不记录附件正文。"""
import json
from hypo_agent.schema import CapabilityDetail, DetailEntity, DetailLabel
from hypo_agent.shared.secrets import sanitize_mail_send_args
from .results import detail_result
from hypo_agent.shared.text_budget import fit_text
from .summaries import result_summary

SUMMARY_CHARS = 4000


def capability_detail(ctx, call, *, result=None, status=None):
    args = sanitize_mail_send_args(call.args) if call.capability_id == "mail.send" else call.args
    cap = next((c for c in ctx.capability.list() if c.id == call.capability_id), None)
    key = "capability_identity:" + call.id
    if cap:
        identity = {"name": cap.title, "transport": cap.transport.type}
        ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, json.dumps(identity)))
    else:
        row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        identity = json.loads(row[0]) if row else None
        if identity is None:
            # 升级前的调用没有传输快照，不能把缺失的数据冒充成样例调用。
            return {"capability_id": call.capability_id, "arguments": args,
                    "status": status or call.status, "reason": "历史调用缺少传输快照，无法确认传输来源"}
    names = ctx.config.current.gate.info_class_names
    labels = []
    # 权限用的声明标签仍留在 CapCall；明细只展示实际返回内容的类别。
    returned = (call.status in ("ok", "failed") and call.result is not None
                and call.result.get("dry_run") is not True)
    for label in call.labels if returned else []:
        node = ctx.store.nodes.get(label.node_id) if label.node_id else None
        labels.append(DetailLabel(info_class=label.info_class,
            name=names.get(label.info_class, label.info_class), node_id=label.node_id,
            node_name=node.name if node else ""))
    value = result if result is not None else call.result
    if call.capability_id == "mail.send" and isinstance(value, dict):
        value = sanitize_mail_send_args(value)
    summary = result_summary(call.capability_id, value, ctx.timezone())
    raw_result = sanitize_mail_send_args(call.result) if call.capability_id == "mail.send" and isinstance(call.result, dict) else call.result
    full_result, truncated = (detail_result(raw_result) if call.status == "ok" and raw_result is not None
                              else (None, False))
    if summary is not None:
        summary = fit_text(summary, SUMMARY_CHARS, how="result")
    if truncated:
        summary = (summary or "调用已完成") + "（完整返回已截断）"
    return CapabilityDetail(capability=DetailEntity(id=call.capability_id, name=identity["name"]),
        arguments=args, result=full_result, result_summary=summary, error=call.last_error,
        labels=labels, transport=identity["transport"], status=status or call.status).model_dump(mode="json")
