import asyncio
import re
from unicodedata import normalize

_SHORT_REPLY = re.compile(
    r"(?:选(?:第)?\s*)?(?:\d+|[一二三四五六七八九十])(?:号|项)?"
    r"|(?:#?\d+[、.：:\s]*)?(?:同意|不同意|拒绝|通过|批准|可以|不可以|继续|停止|取消|稍后)"
    r"|(?:(?:好[的]?|嗯+|行)[，,、 ]+)?(?:好[的呀啊吧嘞]?|行[的啊吧]?|嗯+|哦+|ok(?:ay)?|yes|no|thx|"
    r"收到(?:了)?|(?:我)?知道了|明白(?:了)?|了解(?:了)?|清楚了|懂了|谢谢(?:你)?|感谢|没问题|"
    r"我(?:已|已经)?(?:回|回复|答复|看|看过|处理好)(?:了|过了)|"
    r"不用(?:了|啦)?|不必(?:了)?|算了|先不用|先这样|就这样|那就这样|已处理|搞定了|等会看)(?:哈|啦|哦|呀|谢谢)?"
)


def _reply_text(text):
    return normalize("NFKC", text).strip().rstrip("。.!！?？、~～ ").casefold()


def suppress_quick_ack(ctx, batch) -> bool:
    from hypo_agent.switchboard.state import text_of

    events = [ctx.store.events.get(event_id) for event_id in batch.event_ids]
    if not events or any(
        not event or event.kind != "message" or any(part.type not in ("text", "voice") for part in event.content)
        for event in events
    ):
        return False
    texts = [_reply_text(text_of([event])) for event in events]
    if all(text and len(text) <= 12 and _SHORT_REPLY.fullmatch(text) for text in texts):
        return True
    if (batch.tags and batch.tags.matter.category == "chat"
            and all(text and len(text) <= 12 for text in texts)):
        return True

    asks = ctx.store.asks.list(status="open", limit=None)
    if not asks:
        return False
    ask_ids = {ask.id for ask in asks}
    options = {_reply_text(option) for ask in asks for option in ask.options}
    for event, text in zip(events, texts):
        if text and text in options:
            continue
        if any(
            (match := re.fullmatch(r"#?" + str(ask.code) + r"[、.：:\s]*(.+)", text))
            and _reply_text(match[1]) in {_reply_text(option) for option in ask.options}
            for ask in asks
        ):
            continue
        target = ctx.store.resolve_reply_target(event) if event.reply_to else None
        if not text or not target or target.ask_id not in ask_ids:
            return False
    return True


def cancel_delayed_ack(ctx, trace_id: str, *, mark_replied: bool = False) -> None:
    from hypo_agent.switchboard.state import load, save

    if mark_replied:
        save(ctx, f"delayed_ack_replied:{trace_id}", True)
    tasks = getattr(ctx, "_delayed_ack_tasks", {})
    # Once the fallback has started submitting, let it reach its best-effort result.
    if trace_id in tasks and not load(ctx, f"fixed_send:snd_ack_{trace_id}"):
        tasks.pop(trace_id).cancel()


def schedule_delayed_ack(ctx, batch, cfg) -> None:
    from hypo_agent.gate.policy import is_owner_target
    from hypo_agent.switchboard.sending import fixed_send
    from hypo_agent.switchboard.state import load

    ack_id = f"snd_ack_{batch.id}"
    replied_key = f"delayed_ack_replied:{batch.id}"
    if ctx.stopping.is_set() or load(ctx, replied_key) or load(ctx, f"fixed_send:{ack_id}"):
        return
    if suppress_quick_ack(ctx, batch):
        ctx.log(batch.id, "B4", "lookup", "短回复或请示答复无需快速确认",
                outcome="skipped", detail={"hook": "quick_ack_hook"})
        return
    tasks = getattr(ctx, "_delayed_ack_tasks", None)
    if tasks is None:
        ctx._delayed_ack_tasks = tasks = {}
    if batch.id in tasks:
        return

    async def send_if_silent():
        try:
            await asyncio.sleep(cfg.routing.quick_ack_delay_s)
            if ctx.stopping.is_set() or load(ctx, replied_key) or suppress_quick_ack(ctx, batch):
                return
            deliveries = ctx.store.deliveries.list(trace_id=batch.id, limit=None)
            if deliveries and all(d.status in ("finished", "failed", "cancelled") for d in deliveries):
                return
            if load(ctx, f"commentary_state:{batch.id}", {}).get("sent_count", 0):
                return
            sends = ctx.store.sends.list(trace_id=batch.id, status_in=("sending", "sent", "dry_run"), limit=None)
            if any(
                send.from_node != "core"
                and (getattr(send.target, "place", None) == batch.place_key or is_owner_target(ctx, send.target))
                for send in sends
            ):
                return
            await fixed_send(ctx, batch, ack_id, cfg.routing.quick_ack_text, "快速确认")
        except Exception:
            ctx.log(batch.id, "B4", "send", "无法完成延迟确认", outcome="failed", refs={"snd_id": ack_id})
        finally:
            if tasks.get(batch.id) is asyncio.current_task():
                tasks.pop(batch.id)

    tasks[batch.id] = asyncio.create_task(send_if_silent())


async def stop_delayed_acks(ctx) -> None:
    tasks = getattr(ctx, "_delayed_ack_tasks", {})
    pending = list(tasks.values())
    tasks.clear()
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
