import re

from hypo_agent.schema import CommentarySayResult
from hypo_agent.switchboard.commentary import emit_commentary, internal_progress, resolve_commentary_place


def noisy_progress(note: str, ctx=None) -> bool:
    stripped = note.strip()
    return (
        len(stripped) < 4 or len(note) > 160 or "\n" in note
        or "```" in note or (stripped.startswith("{") and stripped.endswith("}"))
        or "proposed_action" in note
        or "仍在推进" in note or bool(re.match(r"^第\s*\d+\s*步", stripped))
        or stripped.startswith(("已启动", "已建立", "正在由", "正在梳理", "正在执行", "开始执行已批准",
                                "执行已批准", "Pi 正在", "ZCode 正在", "ACP 第", "ACP（"))
        or bool(re.search(r"`[^`]*(?:/|--)[^`]*`|\b(?:hypo-vault|passbridge)\b", note, re.IGNORECASE))
        or bool(re.search(r"\bhypo-exp\b|SKILL\.md", note, re.IGNORECASE))
        or internal_progress(note, ctx)
    )


async def bridge_worker_progress(ctx, task, step: int, note: str, *, origin_dlv_id: str | None = None,
                                 phase: str = "readonly") -> CommentarySayResult | None:
    if phase == "polish" or noisy_progress(note, ctx):
        return None
    delivery = ctx.store.deliveries.get(origin_dlv_id) if origin_dlv_id else None
    if not delivery or not delivery.reply_place:
        delivery = next((d for d in ctx.store.deliveries.list(trace_id=task.trace_id, limit=None)
                         if d.reply_place), delivery)
    if not delivery:
        return None
    place = resolve_commentary_place(ctx, trace_id=task.trace_id, delivery=delivery)
    if not place or not ctx.is_owner_place(place):
        return None

    return await emit_commentary(ctx, trace_id=task.trace_id, place_key=place,
                                 text=note, source="worker", dlv_id=delivery.id)
