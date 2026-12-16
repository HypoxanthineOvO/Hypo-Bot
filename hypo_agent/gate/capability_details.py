"""能力检查记录授权策略，不虚构外发接收者或等级。"""
from hypo_agent.schema.journal_details import GateDetail, GateLabelSource, CapabilityGateCheck


class CapabilityDetails:
    def capability_detail(self, call, capability, decision, reason, *, matched=None, outside=(), dry_run=False):
        return GateDetail(labels=[GateLabelSource(label=self.detail_label(label), sources=["capability_result"])
            for label in call.labels], recipient=None, checks=[], decision=decision, reason=reason,
            capability_check=CapabilityGateCheck(capability=self.entity(capability), effect=capability.effect,
                gate=capability.gate, allow_matched=matched, args_outside_allow=list(outside), dry_run=dry_run))

    def save_capability_gate(self, call, detail, module="E1", outcome="ok"):
        data = detail.model_dump(mode="json")
        with self.ctx.store.transaction():
            if module == "E1":
                self.meta_put("gate:cap_detail:" + call.id, data)
            return self.ctx.store.cap_calls.put(call, self.ctx.entry(call.trace_id, module, "capability",
                "能力演习" if module == "E5" else "能力检查待答复" if detail.decision == "ask_owner"
                else "能力检查已拒绝" if detail.decision == "block" else "能力检查通过",
                outcome=outcome, refs={"cap_id": call.id}, detail=data))

    def record_capability_answer(self, call, approved, ask):
        raw = self.meta_get("gate:cap_detail:" + call.id)
        detail = GateDetail.model_validate(raw) if raw else GateDetail()
        detail.decision = "allow" if approved else "block"
        detail.reason = ("本人这次批准，不重新检查" if approved else "本人未同意本次执行" if ask.answer
            else "请示随失败派送关闭，不执行" if self.meta_get("gate:ask_closed:" + ask.id)
            else "请示已过期，未获得授权，不执行")
        if detail.capability_check:
            detail.capability_check.owner_approved = approved if ask.answer else None
        with self.ctx.store.transaction():
            self.meta_put("gate:cap_detail:" + call.id, detail.model_dump(mode="json"))
            self.ctx.log(call.trace_id, "E2", "capability", "能力授权已记录",
                refs={"cap_id": call.id, "ask_id": ask.id}, detail=detail.model_dump(mode="json"),
                outcome="ok" if approved else "blocked")
        return detail
