"""档案标签从来源继承；发言人的读取范围由核心计算。"""
import json

from hypo_agent.store.labels import delivery_groups, event_labels, registered_rule, unique
from hypo_agent.schema import AgentError, Label
from hypo_agent.shared.temporal import PROGRESS_TYPES, STATE_KINDS


def quote_labels(ctx, quote_id):
    row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (f"archive_quote_labels:{quote_id}",)).fetchone()
    return [Label.model_validate(label) for label in json.loads(row[0])] if row else []


def save_quote(ctx, quote, labels, entry):
    with ctx.store.transaction():
        ctx.store.quotes.put(quote, entry)
        if labels:
            ctx.store.db.execute("INSERT INTO meta(key,value) VALUES(?,?)", (f"archive_quote_labels:{quote.id}",
                json.dumps([label.model_dump(mode="json") for label in labels], ensure_ascii=False)))


def labels_for(ctx, kind, obj):
    if kind == "quote":
        event = ctx.store.events.get(obj.event_id)
        labels = [*quote_labels(ctx, obj.id), *(event_labels(ctx.store, event) if event else [])]
        for ref in obj.attached_to:
            card = ctx.store.objects.get(ref)
            node = ctx.store.nodes.get(ref)
            if card:
                labels.extend(card.labels)
            elif node:
                labels.extend(node.base_labels)
            else:
                # 挂靠对象已丢失，不能把原话误当成公开内容。
                labels.append(Label(info_class="unclassified"))
        return unique(labels)
    if kind == "node":
        return obj.base_labels
    if kind == "state_ref":
        cap = next((c for c in ctx.capability.list() if c.id == obj.capability_id), None)
        return cap.labels if cap else []
    return getattr(obj, "labels", [])


def source_labels(ctx, refs):
    labels = []
    for ref in refs:
        if ref.startswith("evt_"):
            event = ctx.store.events.get(ref)
            if event:
                labels.extend(event_labels(ctx.store, event))
        elif ref.startswith("qt_"):
            quote = ctx.store.quotes.get(ref)
            if quote:
                labels.extend(labels_for(ctx, "quote", quote))
    return labels


def write_floor(ctx, node, delivery_id, refs, *, kind):
    if not ctx.config.current.gate.enforce_label_levels:
        return []
    reads, sources = delivery_groups(ctx.store, delivery_id)
    context = unique([*reads, *node.seen_labels, *sources, *source_labels(ctx, refs)])
    defaults = node.base_labels if delivery_id else []
    if kind in ("guide", "deadline"):
        # Guide 会在 Bootstrap 直接分发，截止观察是无标签的元数据。
        # 普通节点默认分类可以提议；已经接触的受限内容和硬限制不能转存。
        for label in context:
            rule = registered_rule(ctx.store, label)
            if not rule or rule.never or rule.min_level > 0 or rule.scope != "global":
                raise AgentError("forbidden", "该类记录不能保存受限档案内容")
        if any(rule and rule.never for rule in (registered_rule(ctx.store, label) for label in defaults)):
            raise AgentError("forbidden", "该类记录不能保存受限档案内容")
    return unique([*defaults, *context])


def require_node(ctx, node_id):
    node = ctx.store.nodes.get(node_id)
    if not node:
        raise AgentError("forbidden", "调用节点没有登记")
    return node


def readable(ctx, node_id, item, *, delivery=None):
    return readable_labels(ctx, require_node(ctx, node_id), item.labels, delivery=delivery)


def readable_labels(ctx, node, labels, *, delivery=None):
    if not ctx.config.current.gate.enforce_label_levels or node.kind != "chat":
        return True
    places = [ctx.store.places.get(key) for key in node.places]
    audience = min((p.audience_level if p else 0 for p in places), default=0)
    for label in labels or [Label(info_class="unclassified")]:
        rule = registered_rule(ctx.store, label)
        # A tool call also requires each label to have a registered rule.
        if (rule is None and delivery is not None) or (rule and rule.never):
            return False
        required = rule.min_level if rule else 4
        if label.info_class == "unclassified":
            required = max(required, 4)
        if required > audience:
            return False
    return True


def require_stable(data):
    kind = data.get("type")
    live_only = {"schedule", "lesson", "lessons", "payment", "payments", "money", "课表", "付款"}
    temporal = data.get("temporal_kind")
    if isinstance(kind, str) and (kind in live_only or (
            kind in PROGRESS_TYPES and not (isinstance(temporal, str) and temporal in STATE_KINDS))):
        raise AgentError("invalid_request", "会变化的事实请保存为状态查询引用，不写进对象卡片")


def check_sources(source_refs):
    if not source_refs or any(not ref or not ref.startswith(("evt_", "qt_")) for ref in source_refs):
        raise AgentError("invalid_request", "每次修改必须注明原话或事件来源")
