"""能力的执行前检查；恢复执行交回能力模块。"""
from hypo_agent.schema import *
from hypo_agent.shared.provenance import (
    _delivery_provenance, _is_all_owner_delivery, _is_external_system_event,
    _is_internal_system_delivery, _worker_origin_id,
)
from .display import approval_explanation, approval_origin, parameter_lines
from .capability_details import CapabilityDetails
from .night_mode import evaluate_night_autonomous
from hypo_agent.schema.journal_details import GateDetail


def within_allow(args, allow):
    if not isinstance(allow, dict) or not allow:
        return False
    # 没有列出的参数不能借部分匹配绕过请示；允许省略可选参数。
    if set(args) - set(allow):
        return False
    for name, value in args.items():
        permitted = allow[name]
        if isinstance(permitted, dict):
            if not isinstance(value, dict) or not within_allow(value, permitted):
                return False
        elif isinstance(permitted, list):
            if not any(type(value) is type(item) and value == item for item in permitted):
                return False
        elif type(value) is not type(permitted) or value != permitted:
            return False
    return True


class CapabilityChecks(CapabilityDetails):
    def night_autonomous(self):
        """Return the current permissions and guidance for autonomous work."""
        return evaluate_night_autonomous(self.ctx)

    def capability_dry_run(self, call, capability):
        if capability.effect not in ("write", "act") or not self.dry_run(dlv_id=call.dlv_id):
            return False
        call.status, call.result = "ok", {"dry_run": True}
        raw = self.meta_get("gate:cap_detail:" + call.id)
        detail = GateDetail.model_validate(raw) if raw else self.capability_detail(
            call, capability, "dry_run", "演习模式，未检查免授权参数范围，也未实际执行", dry_run=True)
        detail.decision, detail.reason = "dry_run", "演习模式，不实际执行"
        if detail.capability_check:
            detail.capability_check.dry_run = True
        if not raw:
            self.save_capability_gate(call, detail)
        self.save_capability_gate(call, detail, "E5")
        return True

    async def capability_verdict(self, call, capability):
        ctx = self.ctx
        old = ctx.store.cap_calls.get(call.id)
        if old:
            if old.capability_id != call.capability_id or old.args != call.args:
                raise AgentError("duplicate", "同一能力调用编号的参数不一致")
            orphan = old.status == "waiting_ask" and not self.blocking_ask("cap_id", old.id)
            if old.status != "received" and not orphan:
                raw = self.meta_get("gate:cap_detail:" + old.id)
                detail = GateDetail.model_validate(raw) if raw else GateDetail()
                detail.reason = "重复能力申请，返回已保存状态，不重新检查"
                ctx.log(old.trace_id, "E1", "capability", "重复能力申请", outcome="skipped",
                    refs={"cap_id": old.id}, detail=detail.model_dump(mode="json"))
                return old
            call = old
        call.labels = [Label(info_class=l.info_class, node_id=l.node_id or call.from_node)
                       for l in capability.labels]
        if capability.id == "mail.send":
            delivery = ctx.store.deliveries.get(call.dlv_id)
            if (capability.effect != "write" or call.from_node != ctx.nodes.director().id
                    or not delivery or delivery.node_id != call.from_node or delivery.expect == "note"
                    or not _is_all_owner_delivery(ctx, delivery)):
                raise AgentError("forbidden", "只有主主任能按本人私聊指示发邮件")
            for field in ("subject", "body", "html"):
                if call.args.get(field) is not None:
                    self.check_mail_text(call.args[field])
            preview = call.args.get("dry_run") is True or self.dry_run(dlv_id=call.dlv_id)
            if preview:
                # Let the adapter build the MIME preview without opening an SMTP session.
                call.args["dry_run"] = True
                call.status = "running"
                detail = self.capability_detail(call, capability, "dry_run", "仅生成邮件预览", dry_run=True)
                return self.save_capability_gate(call, detail)
        if self.capability_dry_run(call, capability):
            return call
        storage_delete = capability.id == "ops.storage.maintain" and call.args.get("action") == "delete_own_path"
        requires_ask = capability.gate == "ask" or storage_delete
        matched = within_allow(call.args, capability.allow) if requires_ask and not storage_delete else False if storage_delete else None
        outside = [name for name, value in call.args.items() if not isinstance(capability.allow, dict)
            or name not in capability.allow or not within_allow({name: value}, {name: capability.allow[name]})] if requires_ask else []
        if not requires_ask or matched:
            call.status = "running"
            reason = "本次全部参数位于已授权范围内" if matched else "登记策略无需本人逐次批准"
            detail = self.capability_detail(call, capability, "allow", reason,
                matched=matched, outside=outside)
            return self.save_capability_gate(call, detail)
        call.status = "received"
        detail = self.capability_detail(call, capability, "ask_owner",
            "登记策略要求本人批准，本次参数未匹配免请示范围",
            matched=matched, outside=outside)
        self.save_capability_gate(call, detail, outcome="blocked")
        delivery = ctx.store.deliveries.get(call.dlv_id)
        fields = parameter_lines(ctx, call.args, capability.id, value_names=capability.value_names)
        question = capability.title if capability.title.startswith(("是否", "要")) else f"要{capability.title}吗？"
        args = AskOwnerArgs(question=question,
            context=AskContext(who="", where="", quote="\n".join(fields),
                guess=approval_explanation(fields, approval_origin(ctx, delivery))), options=["同意", "拒绝"])
        await self.new_ask(call.trace_id, call.from_node, args, CapBlock(cap_id=call.id))
        return ctx.store.cap_calls.require(call.id)
