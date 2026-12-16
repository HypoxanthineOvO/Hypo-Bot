"""接收等级的计算结果同时用于裁决和明细。"""
from hypo_agent.schema import PersonTarget
from hypo_agent.schema.journal_details import GateLevelCalculation


class Levels:
    def person_basis(self, person, rule):
        if not person or not person.confirmed_by_owner:
            return "对方未登记或未经本人确认，按 0 处理"
        if person.is_owner:
            return "对方是本人，等级为 4"
        return "取已确认的全局等级" if rule.scope == "global" else "取在标签所属节点的关系等级；无关系记录时为 0"

    def level_calculation(self, request, label, rule):
        ctx = self.ctx
        if isinstance(request.target, PersonTarget):
            person = ctx.store.persons.get(request.target.person_id)
            level = self.person_level(person, label, rule)
            return GateLevelCalculation(person_level=level, result=level,
                explanation=self.person_basis(person, rule)), False
        place = ctx.store.places.get(request.target.place)
        if not place:
            return GateLevelCalculation(result=0, explanation="目标场所未登记，按等级 0 处理"), False
        audience = place.audience_level
        if place.kind == "direct":
            person = ctx.store.persons.get(place.peer_person_id) if place.peer_person_id else None
            level = self.person_level(person, label, rule)
            return GateLevelCalculation(place_level=audience, person_level=level, result=min(audience, level),
                explanation=self.person_basis(person, rule) + "；私聊按对方与场所等级取较小值"), False
        fixed = None
        if rule.scope == "node":
            node = ctx.store.nodes.get(label.node_id) if label.node_id else None
            fixed = bool(node and place.place_key in node.places)
            if not fixed:
                audience = 0
        calculation = GateLevelCalculation(place_level=place.audience_level,
            fixed_to_node=fixed, result=audience, explanation="按群场所等级计算")
        prefix = "群未固定归属标签节点，场所可见等级按 0 处理；" if fixed is False else ""
        origin = self.source_delivery(request)
        if not origin:
            calculation.result = 0 if request.dlv_id else audience
            calculation.explanation = prefix + ("派送来源缺失，不能扩大群回复范围" if request.dlv_id else "核心通知没有消息来源，只看群场所等级")
            return calculation, False
        same_group = any(event.kind == "message" and event.place
            and f"{event.channel_id}:{event.place.id}" == place.place_key for event in origin.events)
        if not same_group:
            calculation.explanation = prefix + "不是同群消息引起的派送，只看群场所等级"
            return calculation, False
        level = self.person_level(self.delivery_person(request), label, rule)
        calculation.speaker_level, calculation.result = level, min(audience, level)
        calculation.explanation = prefix + "同群消息引起的回复，按场所可见等级与主要发言人等级取较小值"
        return calculation, audience < rule.min_level <= level
