from hypo_agent.schema import Delivery, NodeCard, Tags, new_id


def owner_tags(owner):
    return Tags(person={"known": owner, "level": 4 if owner else 0}, from_owner=owner,
        to_assistant=True, matter={"category": "chitchat", "about_owner": 0, "needs_action": 1, "urgent": 0},
        owner_node=[], route={"action": "director", "reason": "测试分流"})


def activity_delivery(ctx, kind="director", owner=False):
    node = ctx.nodes.director() if kind == "director" else NodeCard(
        id=new_id("nd"), name="测试经理" if kind == "manager" else "测试发言人", kind=kind, scope="测试")
    if kind != "director":
        ctx.store.nodes.put(node)
    item = Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=node.id,
                    events=[], expect="reply", status="submitted", tags=owner_tags(owner))
    ctx.store.deliveries.put(item)
    return node, item
