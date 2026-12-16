import hashlib
from hypo_agent.realtime import reserve_effect
from hypo_agent.runtime.commentary_hook import schedule_delayed_ack, suppress_quick_ack
from hypo_agent.schema import PlaceTarget, SendContent, SendRequest
from .state import load, save


def owner_place(ctx, key):
    return ctx.is_owner_place(key)


async def fixed_send(ctx, batch, id, text, purpose):
    # 失败也不重试；先记尝试，重启后不会补发第二次确认。
    key = f"fixed_send:{id}"
    with ctx.store.transaction():
        if load(ctx, key) or not reserve_effect(ctx, batch.id):
            return
        save(ctx, key, True)
    request = SendRequest(id=id, trace_id=batch.id, from_node="core", kind="say",
        target=PlaceTarget(place=batch.place_key), content=[SendContent(type="text", text=text)],
        content_hash=hashlib.sha256(text.encode()).hexdigest(), source_refs=batch.event_ids)
    try:
        result = await ctx.gate.submit(request)
        failed = result.status in ("failed", "blocked", "unknown")
        ctx.log(batch.id, "B4", "send", f"{purpose}未能发出" if failed else f"已提交{purpose}",
            outcome="failed" if failed else "ok", refs={"snd_id": id}, config_version=batch.config_version)
    except Exception:
        ctx.log(batch.id, "B4", "send", f"{purpose}未能发出，不再重试", outcome="failed",
                refs={"snd_id": id}, config_version=batch.config_version)


async def quick_ack(ctx, batch, cfg):
    if not (cfg.routing.quick_ack_text or "").strip():
        return
    if not (batch.tags and batch.tags.from_owner and batch.tags.to_assistant and owner_place(ctx, batch.place_key)):
        return
    if suppress_quick_ack(ctx, batch):
        return
    result = load(ctx, f"judge:{batch.id}:matter")
    if cfg.routing.quick_ack_delay_s <= 0:
        if not (result and batch.tags.matter and batch.tags.matter.category == "task"
                and result["confidence"] >= cfg.routing.quick_ack_threshold):
            return
        await fixed_send(ctx, batch, f"snd_ack_{batch.id}", cfg.routing.quick_ack_text, "快速确认")
    else:
        if (result and batch.tags.matter and batch.tags.matter.category == "chat"
                and result["confidence"] >= cfg.routing.quick_ack_threshold):
            return
        schedule_delayed_ack(ctx, batch, cfg)
