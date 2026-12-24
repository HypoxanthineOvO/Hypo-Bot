"""Read event and delivery origins without binding paired accounts or mutating messages."""
import json


def _direct_identify(ctx, event, *, fast=False):
    person = ctx.store.person_by_account(event.channel_id, event.sender.account) if event.sender else None
    if event.channel_id == "console":
        person = ctx.owner()
    owner = (event.channel_id == "console" or bool(person and person.is_owner)
             or (event.seen_from == "owner" and bool(event.from_self)))
    to_assistant = (event.channel_id == "console" or event.addressed_to_assistant or bool(
        event.place and event.place.kind == "direct" and event.seen_from == "assistant"))
    if (not to_assistant and event.kind == "message" and event.reply_to
            and not (event.seen_from == "assistant" and event.from_self)):
        channel = next((c for c in ctx.config.current.channels.channels
                        if c.id == event.channel_id), None)
        from_assistant = bool(
            event.sender and channel and channel.seen_from == "assistant"
            and event.sender.account == channel.self_account
        )
        if not from_assistant:
            if fast:
                to_assistant = ctx.store.reply_targets_assistant(event)
            else:
                target = ctx.store.resolve_reply_target(event)
                to_assistant = target is not None and target.role == "assistant"
    return person, owner, to_assistant


def _provenance_events(ctx, event):
    events, visited = [], set()
    for _ in range(8):
        if event is None or event.id in visited:
            return None
        visited.add(event.id)
        events.append(event)
        payload = event.payload or {}
        if "source_event_id" not in payload:
            return events
        source_id = payload["source_event_id"]
        if not isinstance(source_id, str) or not source_id:
            return None
        event = ctx.store.events.get(source_id)
    return None


def _worker_origin_id(ctx, task):
    row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (f"worker:meta:{task.id}",)).fetchone()
    if row:
        try:
            meta = json.loads(row[0])
        except ValueError:
            return None
        if isinstance(meta, dict):
            origin_id = meta.get("origin_dlv_id") or meta.get("delivery_id") or meta.get("dlv_id")
            if origin_id:
                return origin_id if isinstance(origin_id, str) else None
    # Older tasks only recorded the batch. Ambiguous roots cannot establish provenance.
    roots = [item.id for item in ctx.store.deliveries.list(trace_id=task.trace_id, limit=None)
             if item.events and not item.origin_dlv_id and not item.id.startswith("dlv_worker_")]
    return roots[0] if len(roots) == 1 else None


def _delivery_provenance(ctx, delivery, *, allow_group_reply_place: bool = False):
    """Collect provenance only when both the delivery chain and event references resolve."""
    chain, events = [], []
    pending = [(delivery, frozenset())]
    while pending:
        current, ancestors = pending.pop()
        if current is None or current.id in ancestors or len(ancestors) >= 8:
            return None
        ancestors |= {current.id}
        chain.append(current)
        if current.reply_place and not allow_group_reply_place:
            place = ctx.store.places.get(current.reply_place)
            if (place and place.kind == "group") or not ctx.is_owner_place(current.reply_place):
                return None
        origin_id = current.origin_dlv_id
        if current.id.startswith("dlv_worker_"):
            if not origin_id:
                facts = current.facts or {}
                report = facts.get("task_report")
                task_id = facts.get("tsk_id") or (report.get("tsk_id") if isinstance(report, dict) else None)
                if (current.expect != "note" or not isinstance(task_id, str) or not task_id
                        or current.id != f"dlv_worker_{task_id}"):
                    return None
                task = ctx.store.tasks.get(task_id)
                if not task or task.trace_id != current.trace_id or task.owner_node != current.node_id:
                    return None
                origin_id = _worker_origin_id(ctx, task)
            source = ctx.store.deliveries.get(origin_id) if origin_id else None
            if not source or source.trace_id != current.trace_id:
                return None
        origins = {origin_id} if origin_id else set()
        for event in current.events:
            sources = _provenance_events(ctx, event)
            if sources is None:
                return None
            events.extend(sources)
        pending.extend((ctx.store.deliveries.get(origin), ancestors) for origin in origins)
    return chain, events


def _is_external_system_event(event):
    event_type = (event.payload or {}).get("type")
    return (event_type in ("group_onboarding", "comms_agent_ask", "contact.request", "wechat_friend_request")
            or event.dedup_key.startswith(("group_onboarded:", "comms_agent:")))


def _is_internal_system_delivery(ctx, delivery) -> bool:
    provenance = _delivery_provenance(ctx, delivery)
    if provenance is None:
        return False
    _, events = provenance
    # Duty emits sched: timers through Inbox.internal, without channel, place or sender.
    return bool(events) and all(
        event.kind in ("timer", "system") and event.channel_id in (None, "", "internal")
        and event.place is None and event.sender is None
        and event.dedup_key.startswith(("sched:", "duty:", "schedule:"))
        and not _is_external_system_event(event)
        for event in events
    )


def _is_all_owner_delivery(ctx, delivery, *, allow_group_owner_messages: bool = False) -> bool:
    provenance = _delivery_provenance(ctx, delivery, allow_group_reply_place=allow_group_owner_messages)
    if provenance is None:
        return False
    _, events = provenance
    saw_owner = False
    for event in events:
        if _is_external_system_event(event):
            return False
        if not allow_group_owner_messages and event.place and event.place.kind == "group":
            return False
        if event.kind != "message":
            continue
        if not event.channel_id or not event.sender:
            return False
        _, owner, _ = _direct_identify(ctx, event)
        if not owner:
            return False
        saw_owner = True
    return saw_owner
