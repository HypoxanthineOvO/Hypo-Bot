"""确认、版本快照和重读派送一起提交，入队失败可按固定编号恢复。"""
import asyncio
from hypo_agent.schema import Delivery, Guide
from .guide_proposals import apply_guide, enqueue_guide_notes, meta_get, meta_put
from .details import write_detail


def build_hook(ctx):
    locks = {}

    async def hook(ask):
        if ask.status == "open":
            return
        async with locks.setdefault(ask.id, asyncio.Lock()):
            key = "guide_proposal:" + ask.id
            resolution_key = "guide_resolution:" + ask.id
            with ctx.store.transaction():
                proposal = meta_get(ctx, key)
                resolution = meta_get(ctx, resolution_key)
                if proposal and not resolution:
                    approved = (ask.status == "answered" and ask.answer is not None
                                and ask.answer.choice == "同意")
                    draft = Guide.model_validate(proposal["guide"])
                    current = ctx.store.guides.get(draft.id)
                    baseline = current.model_dump(mode="json") if current else None
                    saved_base = proposal["base"]
                    if saved_base:
                        saved_base = Guide.model_validate(saved_base).model_dump(mode="json")
                    stale = baseline != saved_base
                    notes = []
                    if approved and not stale:
                        draft.confirmed_at = ctx.now()
                        draft.version = current.version + 1 if current else 1
                        notes = apply_guide(ctx, draft, current, trace_id=ask.trace_id,
                                            node_id=ask.from_node, effect_id=ask.id, ask_id=ask.id)
                    else:
                        ctx.log(ask.trace_id, "F4", "archive_write",
                            "判断方式已有更新，旧提议不覆盖当前版本" if approved and stale else
                            "判断方式提议未获同意，已丢弃，当前版本不变",
                            outcome="blocked", refs={"ask_id": ask.id, "node_id": ask.from_node},
                            detail=write_detail("guide", draft, draft.source_refs,
                                before_version=(proposal["base"] or {}).get("version", 0),
                                status="stale" if approved and stale else "rejected"))
                        if approved and stale:
                            note = Delivery(id="dlv_guide_conflict_" + ask.id, trace_id=ask.trace_id,
                                node_id=ask.from_node, events=[], expect="note", status="queued",
                                facts={"type": "guide_update_rejected", "guide_id": draft.id,
                                    "reason": "这条判断方式在此期间已被改过，这次修改没有生效"})
                            ctx.store.deliveries.put(note)
                            notes.append(note.id)
                    resolution = {"notes": notes, "enqueued": [],
                        "status": "applied" if approved and not stale else "stale" if approved else "rejected",
                        "version": draft.version if approved and not stale else None}
                    meta_put(ctx, resolution_key, resolution)
                    ctx.store.db.execute("DELETE FROM meta WHERE key=?", (key,))
            await enqueue_guide_notes(ctx, resolution_key)
    return hook
