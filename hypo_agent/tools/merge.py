from hypo_agent.schema import AgentError, ProposeResult
from .wording import human, spaced


def validate_merge(ctx, source_id, target_id):
    source = ctx.store.nodes.require(source_id)
    target = ctx.store.nodes.require(target_id)
    if source.id == target.id or source.kind != target.kind or source.kind == "director":
        raise AgentError("forbidden", "只能合并同类型的两个非主任节点")
    if source.state == "archived" or target.state == "archived":
        raise AgentError("forbidden", "已归档节点不能再合并")
    return source, target


def merge_nodes(ctx, source_id, target_id, trace_id):
    source, target = validate_merge(ctx, source_id, target_id)
    target.aliases = list(dict.fromkeys([*target.aliases, source.name, *source.aliases]))
    target.places = list(dict.fromkeys([*target.places, *source.places]))
    for field in ("base_labels", "seen_labels"):
        setattr(target, field, list({(label.info_class, label.node_id): label for label in
            [*getattr(target, field), *getattr(source, field)]}.values()))
    with ctx.store.transaction():
        source.state, source.places = "archived", []
        ctx.store.nodes.put(source)
        ctx.store.nodes.put(target)
        for child in ctx.store.nodes.list(parent_id=source.id):
            child.parent_id = target.id
            ctx.store.nodes.put(child)
        for task in ctx.store.tasks.list(owner_node=source.id):
            task.owner_node = target.id
            ctx.store.tasks.put(task)
        for delivery in ctx.store.deliveries.list(node_id=source.id, status="queued"):
            delivery.node_id = target.id
            ctx.store.deliveries.put(delivery)
        ctx.log(trace_id, "F3", "archive_write", spaced(
            f"{human(source.name, '来源节点')}并入了{human(target.name, '目标节点')}"),
                refs={"node_id": target.id}, detail={"source": source.id, "target": target.id})
    return ProposeResult(id=target.id, status="applied")
