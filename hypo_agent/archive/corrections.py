"""Link an explicit owner correction without editing either original quote."""
from hypo_agent.schema import AgentError, Quote, new_id
from .details import write_detail
from .policy import labels_for, save_quote, unique, write_floor


def related_quote(ctx, direction, quote_id):
    row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?",
        (f"archive_correction:{direction}:{quote_id}",)).fetchone()
    return row[0] if row else None


def record(ctx, args, node, delivery):
    if set(args.data) != {"supersedes"} or not isinstance(args.data["supersedes"], str):
        raise AgentError("invalid_request", "纠正只需指定被覆盖的原话编号 supersedes")
    if (len(args.source_refs) != 1 or not args.source_refs[0].startswith("evt_")
            or args.source_refs[0] not in {event.id for event in delivery.events}):
        raise AgentError("invalid_request", "纠正须注明本次派送中本人消息的事件编号")
    event = ctx.store.events.require(args.source_refs[0])
    owner = ctx.owner()
    account = event.sender.account if event.sender else None
    is_owner = (event.channel_id == "console" and account == "console-owner"
                and event.place is not None and event.place.id == "owner") or any(
                    a.channel_id == event.channel_id and a.account == account for a in owner.accounts)
    if not is_owner or event.kind != "message" or event.disposition != "accepted":
        raise AgentError("forbidden", "只有已登记的本人消息能覆盖旧理解")
    text = "\n".join(part.text for part in event.content if part.type == "text" and part.text is not None)
    if not text.strip():
        raise AgentError("invalid_request", "纠正事件须有本人文字原话")

    with ctx.store.transaction():
        old = ctx.store.quotes.require(args.data["supersedes"])
        old_event = ctx.store.events.get(old.event_id)
        if event.occurred_at <= (old_event.occurred_at if old_event else old.at):
            raise AgentError("invalid_request", "纠正消息必须晚于被覆盖的原话")
        if related_quote(ctx, "next", old.id):
            raise AgentError("duplicate", "这条原话已被覆盖，请核对当前原话再更正")
        floor = write_floor(ctx, node, delivery.id, args.source_refs, kind="quote")
        quote = Quote(id=new_id("qt"), text=text, speaker=owner.id, event_id=event.id,
                      at=event.occurred_at, attached_to=old.attached_to, temporal_kind=old.temporal_kind,
                      as_of=event.occurred_at if old.temporal_kind or old.expires_at else None,
                      expires_at=old.expires_at)
        labels = unique([*labels_for(ctx, "quote", old), *floor])
        detail = {**write_detail("quote", quote, args.source_refs), "supersedes": old.id}
        save_quote(ctx, quote, labels, ctx.entry(delivery.trace_id, "F4", "archive_write", "本人纠正已保存",
            refs={"node_id": node.id}, detail=detail))
        ctx.store.db.executemany("INSERT INTO meta(key, value) VALUES(?, ?)", [
            (f"archive_correction:next:{old.id}", quote.id),
            (f"archive_correction:previous:{quote.id}", old.id),
        ])
    return quote
