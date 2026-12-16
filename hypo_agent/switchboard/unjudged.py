"""判断器不可用时，不把私聊或点名的消息扣在等待队列里。"""
from hypo_agent.schema import Matter, OwnerNode, Route
from .state import identify, save
from .wording import join_summary

OWNER_BYPASS_REASON = "判断器全部不可用，本人私聊直通主任"


def is_owner_private_batch(ctx, batch, events) -> bool:
    if not ctx.is_owner_place(batch.place_key):
        return False
    if batch.tags and batch.tags.from_owner:
        return True
    return any(e.kind == "message" and identify(ctx, e)[1] for e in events)


def needs_immediate_route(events, *, allow_owner_direct=True):
    return any(
        e.kind == "message"
        and (
            (e.place and e.place.kind == "direct" and (allow_owner_direct or e.seen_from != "owner"))
            or e.addressed_to_assistant
            or e.mentions_owner
        )
        for e in events
    )


def mark_unjudged(ctx, batch, events, cfg=None):
    owner_private = is_owner_private_batch(ctx, batch, events)
    allow_owner_direct = (cfg.routing.unjudged_owner_direct if cfg else ctx.config.current.routing.unjudged_owner_direct)
    if not owner_private and not needs_immediate_route(events, allow_owner_direct=allow_owner_direct):
        return False
    director = ctx.nodes.director()
    if owner_private:
        batch.tags.matter = Matter(category="unknown", about_owner=0, needs_action=0, urgent=0)
        batch.tags.owner_node = []
        batch.tags.route = Route(action="director", node_id=director.id, reason=OWNER_BYPASS_REASON)
        batch.stage, batch.status = "B3", "closed"
        with ctx.store.transaction():
            save(ctx, f"owner_judge_bypass:{batch.id}", True)
            save(ctx, f"unjudged:{batch.id}", True)
            ctx.store.batches.put(batch)
        return True
    bound = next((n for n in ctx.store.nodes.list(state="active", limit=None)
                  if batch.place_key in n.places), None)
    node = bound or ctx.nodes.director_for(batch.place_key)
    batch.tags.matter = Matter(category="unknown", about_owner=0, needs_action=0, urgent=0)
    # 绑定是场所事实，不是模型猜测；未绑定时不造归属把握。
    batch.tags.owner_node = [OwnerNode(node_id=bound.id, confidence=1, by="binding")] if bound else []
    batch.tags.route = Route(action="direct" if bound else "director", node_id=node.id,
        reason=join_summary("判断器不可用，未经判断，先交给", node.name))
    batch.stage, batch.status = "B3", "closed"
    with ctx.store.transaction():
        save(ctx, f"unjudged:{batch.id}", True)
        ctx.store.batches.put(batch)
    return True
