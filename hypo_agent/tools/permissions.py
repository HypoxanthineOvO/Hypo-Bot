from hypo_agent.store.labels import registered_rule
from hypo_agent.archive.guidance import PROJECTION_KINDS
from hypo_agent.schema import AgentError, Label


def require_send_target(node, place, *, notify_owner=False):
    if node.kind == "chat" and (notify_owner or place not in node.places):
        raise AgentError("forbidden", "发言人只能向自己的场所发消息")


def readable(ctx, node, delivery, item):
    if not ctx.config.current.gate.enforce_label_levels:
        return True
    if node.kind != "chat":
        return True
    places = [delivery.reply_place] if delivery.reply_place in node.places else node.places
    audience = min((ctx.store.places.get(key).audience_level
                    if ctx.store.places.get(key) else 0 for key in places), default=0)
    for label in item.labels or [Label(info_class="unclassified")]:
        rule = registered_rule(ctx.store, label)
        if rule is None or rule.never or rule.min_level > audience:
            return False
    return True


def remember(ctx, node, delivery, labels):
    if not ctx.config.current.gate.enforce_label_levels:
        return
    labels = labels or [Label(info_class="unclassified")]
    with ctx.store.transaction():
        ctx.store.append_delivery_labels(delivery.id, labels)
        current = ctx.store.nodes.require(node.id)
        current.seen_labels = list({label.model_dump_json(): label for label in
                                   [*current.seen_labels, *labels]}.values())
        ctx.store.nodes.put(current)


def remember_result(ctx, node, delivery, name, result):
    if not ctx.config.current.gate.enforce_label_levels:
        return
    if name == "archive.search":
        groups = [item.get("labels", []) for item in result.get("items", [])]
    elif name == "archive.read" and result["item"]["kind"] not in PROJECTION_KINDS:
        item = result["item"]
        if item["kind"] == "place_summary" and not item["labels"]:
            return
        groups = [item.get("labels", [])]
    elif name == "capability.call" and result.get("status") == "ok":
        groups = [result.get("labels", [])]
    else:
        return
    for labels in groups:
        remember(ctx, node, delivery, [Label.model_validate(label) for label in labels])
