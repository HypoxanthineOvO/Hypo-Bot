"""归属与分流的实际条件、门槛及去向。"""
from hypo_agent.schema import DetailEntity, RouteCheck, RouteDetail
from .state import load


RULES = {1: "内部事件按指定节点交办，未指定的交主任", 2: "本人对助手说的话交主任",
    3: "场所固定绑定或归属把握达标，且需要处理，直达该节点",
    4: "需要处理但归属不明或发言人未登记，交主任", 5: "其余消息只记流水账",
    6: "判断器不可用时，私聊、提到助手或提到本人的消息不等补判：有绑定直达，其余交主任",
    7: "判断器不可用且以上均不满足，暂缓，恢复后补判"}
GROUP_RULES = {
    8: "发言权限待确认或发言人未经本人确认，由主任请示",
    9: "已授权群按发言人优先级和点名意图处理",
    10: "疑似捣乱或诱导越权且无需处理，只记流水账",
    11: "静默群未完成判断，仅记录点名消息",
    12: "已授权群启用了主动插话，交归属节点或主任自然接话",
    13: "该群已有待处理派送或上一轮插话后无人接话，本批仅记录",
}
ASSISTANT_DIRECT_REASON = "助手私聊默认答复"
ASSISTANT_DIRECT_RULE = "助手私聊默认答复，归属明确时直达，其余交主任"


def entity(ctx, id):
    if id == "core":
        return DetailEntity(id=id, name="核心程序")
    node = ctx.store.nodes.get(id) if id else None
    return DetailEntity(id=id, name=node.name if node else "未登记的节点") if id else None


def bound_check(bound):
    return RouteCheck(name="场所固定绑定", value=None, threshold=None, met=bound)


def ownership_detail(ctx, batch, cfg, bound=False):
    top = batch.tags.owner_node[0] if batch.tags.owner_node else None
    check = bound_check(True) if bound else RouteCheck(name="归属把握",
        value=top.confidence if top else None, threshold=cfg.routing.direct_threshold,
        met=top.confidence >= cfg.routing.direct_threshold if top else False)
    return RouteDetail(checks=[check], rule_number=None,
        rule_text="按场所固定绑定归属" if bound else "判断器给出候选归属，尚待分流",
        action="direct" if top else "hold", target=entity(ctx, top.node_id) if top else None)


def routing_detail(ctx, batch, event, cfg, *, core=False, group_rule=None):
    tags, route = batch.tags, batch.tags.route
    checks = []
    unjudged = load(ctx, f"unjudged:{batch.id}", False)
    if event.kind != "message":
        number = 1
    elif tags.from_owner and (tags.to_assistant or load(ctx, f"owner_judge_bypass:{batch.id}", False)):
        number = 2
    elif route.reason_code == "stand_in":
        number = 15
    elif group_rule is not None:
        number = group_rule
    elif unjudged and route.action != "record_only":
        number = 6
        checks = [bound_check(bool(tags.owner_node))]
    elif route.action == "hold":
        number = 7
    else:
        top = tags.owner_node[0] if tags.owner_node else None
        bound = bool(top and top.by == "binding")
        clear = bool(top and (bound or top.confidence >= cfg.routing.direct_threshold))
        judged = tags.matter.category not in ("unknown", "untranscribed")
        needed = tags.matter.needs_action >= cfg.routing.needs_action_threshold
        checks.append(bound_check(True) if bound else RouteCheck(name="归属把握",
            value=top.confidence if top else None, threshold=cfg.routing.direct_threshold, met=clear))
        if route.reason == ASSISTANT_DIRECT_REASON:
            number = 14
        else:
            checks.append(RouteCheck(name="需要处理", value=tags.matter.needs_action if judged else None,
                threshold=cfg.routing.needs_action_threshold, met=needed if judged else None))
            if route.action == "record_only":
                number = 5
            else:
                number = 3 if clear and needed else 4 if needed and (not clear or not tags.person.known) else 5
            if number != 3 and needed:
                checks.append(RouteCheck(name="发言人已登记", value=None, threshold=None, met=tags.person.known))
    options = {**RULES, **GROUP_RULES} if group_rule is not None else RULES
    if number == 15:
        options = {**options, 15: route.reason}
    if number == 14:
        options = {**options, 14: ASSISTANT_DIRECT_RULE}
    rules = [{"number": n, "text": text, "matched": n == number} for n, text in options.items()]
    return RouteDetail(rules=rules, checks=checks, rule_number=number, rule_text=options[number],
        action="core" if core else route.action,
        target=entity(ctx, "core" if core else route.node_id), unjudged=unjudged)
