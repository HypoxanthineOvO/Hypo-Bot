"""活动归属取发起节点和最初派送；来源身份取实际底座。"""
def backend_identity(backend):
    return backend.name, backend.implementation


def from_owner(ctx, delivery):
    if delivery is None:
        return False
    if delivery.expect == "note":
        visited = {delivery.id}
        while delivery.origin_dlv_id:
            if delivery.origin_dlv_id in visited:
                return False
            visited.add(delivery.origin_dlv_id)
            delivery = ctx.store.deliveries.get(delivery.origin_dlv_id)
            if delivery is None:
                return False
    return bool(delivery.tags and delivery.tags.from_owner)


def activity_module(self, node_id, delivery, tool_name=None):
    node = self.ctx.store.nodes.get(node_id)
    if node is None:
        return "core"
    if node.kind == "chat":
        return "D3"
    if node.kind == "manager":
        return "D1"
    if tool_name == "ask.answer":
        return "C1"
    if tool_name in ("node.propose", "people.propose"):
        return "C4"
    if tool_name in ("route.handoff", "worker.spawn", "worker.inject") or (tool_name or "").startswith("task."):
        return "C3"
    return "C1" if from_owner(self.ctx, delivery) else "C2"
