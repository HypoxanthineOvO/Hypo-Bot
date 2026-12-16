"""Read-only conversation and task lookups scoped to the calling node."""
from collections import Counter
from datetime import timedelta
from functools import cache
from itertools import batched, islice
from hypo_agent.timezones import get_timezone

from hypo_agent.archive.policy import labels_for, readable_labels
from hypo_agent.core.conversation import context_message, has_never_labels, open_asks, owner_place_visible_to_node
from hypo_agent.store.labels import TimelineAttachments, event_labels, registered_rule, unique
from hypo_agent.schema import (
    AgentError, ArchiveItem, ArchiveReadResult, ContextMessagesArgs, ContextMessagesResult, ContextNoticesResult,
    Delivery, Label, TaskListResult, effective_speak_policy,
)
from hypo_agent.store.timeline import event_place, matches_query
from .permissions import remember

INTERNAL_CHANNELS = frozenset({"ops", "console", "system"})
PLACE_SUMMARY = "place_summary"


def place_summary(ctx, node, delivery, identifier):
    if not identifier.startswith("place:"):
        return None
    key = identifier.removeprefix("place:")
    if key != delivery.reply_place or (node.kind != "director" and ctx.is_owner_place(key)):
        raise AgentError("forbidden", "只能读取当前派送的群聊摘要")
    message_scope(ctx, node, delivery, ContextMessagesArgs(place_key=key))
    place = ctx.store.places.get(key)
    if not place or place.kind != "group":
        raise AgentError("not_found", "当前场所没有群聊摘要")
    data = {"place_key": key, "title": place.title, "kind": place.kind, "speak_policy": effective_speak_policy(place)}
    members, labels = [], []
    if place.profile:
        for member in place.profile.key_members:
            person = ctx.store.persons.get(member.person_id)
            role = member.role
            row = {}
            if person:
                person_labels = labels_for(ctx, "person", person)
                if readable_labels(ctx, node, person_labels):
                    row = {"person_id": person.id, "name": person.name}
                    role = role or (person.profile.role if person.profile else None)
                    labels.extend(person_labels or [Label(info_class="unclassified")])
            if role:
                row["role"] = role
            if row:
                members.append(row)
    data["key_members"] = members
    return ArchiveReadResult(item=ArchiveItem(id=identifier, kind=PLACE_SUMMARY, data=data, labels=unique(labels)))


def manager_message_scope(ctx, node, delivery):
    store = ctx.store
    places = set(node.places)
    if delivery.reply_place:
        places.add(delivery.reply_place)
    readonly_channels = {channel.id for channel in ctx.config.current.channels.channels
                         if channel.seen_from == "owner"}
    ids = set()

    def add_refs(handled):
        ids.update(event.id for event in handled.events)
        refs = (handled.facts or {}).get("source_refs")
        origin = store.sends.get(handled.origin_snd_id) if handled.origin_snd_id else None
        for ref in [*(refs if isinstance(refs, list) else []), *(origin.source_refs if origin else ())]:
            if isinstance(ref, str):
                quote = store.quotes.get(ref)
                ids.add(quote.event_id if quote else ref)

    add_refs(delivery)
    # A current, explicit source reference can authorize its external conversation.
    current_refs = (delivery.facts or {}).get("source_refs")
    source_floor = ctx.now() - timedelta(hours=ctx.config.current.runtime.context_window_hours)
    if isinstance(current_refs, list):
        for ref in current_refs:
            if not isinstance(ref, str):
                continue
            quote = store.quotes.get(ref)
            event = store.events.get(quote.event_id if quote else ref)
            if event and event.occurred_at >= source_floor and (place := event_place(event)) and not ctx.is_owner_place(place):
                row = next(store.iter_context_timeline(place_key=place, evt_ids=[event.id]), None)
                if row:
                    load_event_labels(store, row, TimelineAttachments(store, [row]))
                    if not has_never_labels(store, row.labels):
                        places.add(place)
    rows = store.db.execute("""SELECT d.data, EXISTS (
            SELECT 1 FROM deliveries f WHERE json_extract(f.data,'$.origin_dlv_id') = +d.id
              AND json_type(f.data,'$.facts.handoff_reason') = 'text'
              AND json_extract(f.data,'$.node_id') <> ?
        )
        FROM deliveries d
        WHERE json_extract(d.data,'$.node_id') = ?
          AND json_extract(d.data,'$.status') IN ('submitted', 'finished', 'failed')
          AND d.id <> ?""", (node.id, node.id, delivery.id))
    for data, handed_off in rows:
        handled = Delivery.model_validate_json(data)
        add_refs(handled)
        if handed_off:
            continue
        readonly_places = {event_place(event) for event in handled.events if event.seen_from == "owner"}
        routed_here = (handled.tags is not None and handled.tags.route.node_id == node.id
                       and handled.reply_place in {event_place(event) for event in handled.events})
        for place in {handled.reply_place, *(event_place(event) for event in handled.events)}:
            if not place:
                continue
            readonly = place in readonly_places or place.split(":", 1)[0] in readonly_channels
            if not readonly or (routed_here and place == handled.reply_place and not ctx.is_owner_place(place)):
                places.add(place)
    return places, ids


def message_scope(ctx, node, delivery, args):
    store = ctx.store
    enforce = ctx.config.current.gate.enforce_label_levels
    if node.kind == "director" or (not enforce and node.kind == "manager"):
        return None, set()
    allowed, refs = (set(node.places), {event.id for event in delivery.events}) if node.kind == "chat" else (
        manager_message_scope(ctx, node, delivery))
    if (args.place_key is not None and args.place_key not in allowed
            or node.kind == "chat" and args.place_key is None):
        raise AgentError("forbidden", "只能查询本节点可见的场所")
    allowed = set(allowed)
    for evt_id in args.evt_ids:
        event = store.events.get(evt_id)
        place = event_place(event) if event else None
        if not place or (place not in allowed and (node.kind == "chat" or evt_id not in refs)):
            raise AgentError("forbidden", "只能按编号查询本节点可见的消息")
        if ctx.is_owner_place(place):
            row = next(store.iter_context_timeline(place_key=place, evt_ids=[evt_id]), None)
            if not row or not owner_place_visible_to_node(node, row, refs, enforce_labels=enforce):
                raise AgentError("forbidden", "只能按编号查询本节点可见的消息")
    # Additional references authorize those ids alone. They do not authorize a place search.
    for evt_id in set(args.evt_ids) & refs:
        event = store.events.get(evt_id)
        if event and (place := event_place(event)):
            allowed.add(place)
    return allowed, refs


def visible_matches(store, node, rows, query, *, enforce_labels: bool = False):
    for row in rows:
        item = context_message(store, node, row, enforce_labels=enforce_labels)
        # Filter the model-facing view, so matches and counts cannot reveal private text.
        if matches_query(query, item.text, item.speaker, item.topic):
            yield row, item


def remember_visible(ctx, node, delivery, selected):
    labels = unique(label for row, item in selected if not item.redacted for label in row.labels)
    if labels:
        remember(ctx, node, delivery, labels)


def load_event_labels(store, row, attachments):
    if row.event:
        labels = event_labels(store, row.event, attachments=attachments)
        row.labels = unique([*row.labels, *labels]) if row.send else labels


def messages(ctx, node, delivery, args):
    store = ctx.store
    enforce = ctx.config.current.gate.enforce_label_levels
    allowed, refs = message_scope(ctx, node, delivery, args)
    query = args.query.strip()
    rows = store.iter_context_timeline(place_key=args.place_key, allowed_places=allowed,
        evt_ids=args.evt_ids, since=args.since, before=args.before, keys_only=not query)
    if enforce and node.kind != "director":
        is_owner_place = cache(ctx.is_owner_place)
        rows = (row for row in rows if not (row.place_key and is_owner_place(row.place_key))
                or owner_place_visible_to_node(node, row, refs, enforce_labels=enforce))

    @cache
    def rule_for(info_class):
        return registered_rule(store, Label(info_class=info_class))

    @cache
    def audience_for(place_key):
        place = store.places.get(place_key) if place_key else None
        return place.audience_level if place else 0

    if query:
        pages = batched(rows, 256)
        tail = 0
    else:
        page = tuple(islice(rows, args.limit))
        pages = (store.hydrate_context_page(page),)
        # With no search terms every authorized row counts, even redacted ones.
        tail = sum(1 for _ in rows)
    selected, total = [], 0
    for page in pages:
        attachments = TimelineAttachments(store, page)
        for row in page:
            load_event_labels(store, row, attachments)
            item = context_message(store, node, row, enforce_labels=enforce, attachments=attachments,
                rule_for=lambda label: rule_for(label.info_class), audience_for=audience_for, query=query)
            if item is not None:
                total += 1
                if len(selected) < args.limit:
                    selected.append((row, item))
    total += tail
    remember_visible(ctx, node, delivery, selected)
    return ContextMessagesResult(items=[item for _, item in selected], total_matched=total,
                                 truncated=total > len(selected))


def owned_filter(node, requested, message, *, enforce_labels: bool = False):
    if node.kind == "manager":
        if not enforce_labels:
            return requested
        if requested is not None and requested != node.id:
            raise AgentError("forbidden", message)
        return node.id
    if node.kind != "director":
        raise AgentError("forbidden", message)
    return requested


def _compact_snippet(text: str, limit: int = 50) -> str:
    single = " ".join((text or "").split())
    return single if len(single) <= limit else single[: limit - 1] + "…"


def _format_hhmm(dt, zone=None) -> str:
    if dt is None:
        return ""
    try:
        return dt.astimezone(zone or get_timezone()).strftime("%H:%M")
    except Exception:
        return ""


def _resolve_origin_event(store, refs: list[str]):
    events = []
    for ref in refs:
        if not isinstance(ref, str):
            continue
        evt = store.events.get(ref)
        if evt is None:
            quote = store.quotes.get(ref)
            if quote:
                evt = store.events.get(quote.event_id)
        if evt is not None and evt.channel_id not in INTERNAL_CHANNELS and event_place(evt):
            events.append(evt)
    if not events:
        return None
    return max(events, key=lambda e: (e.occurred_at, e.id))


def _attach_notice_followup(ctx, node, item, place_cache: dict):
    if item.redacted or not item.source_refs:
        return item
    origin = _resolve_origin_event(ctx.store, item.source_refs)
    if origin is None:
        return item
    origin_place = event_place(origin)
    if not origin_place or origin_place == item.place_key:
        return item
    if node.kind != "director":
        if origin.seen_from == "owner" or ctx.is_owner_place(origin_place) or origin_place not in node.places:
            return item
    if origin_place not in place_cache:
        place_cache[origin_place] = ctx.store._timeline({origin_place})
    timeline = place_cache[origin_place]
    origin_order_row = ctx.store.db.execute("SELECT rowid FROM events WHERE id=?", (origin.id,)).fetchone()
    origin_order = origin_order_row[0] if origin_order_row else 0
    enforce = ctx.config.current.gate.enforce_label_levels
    after = [
        row for row in timeline
        if row.evt_id != origin.id
        and row.at is not None
        and (row.at > origin.occurred_at or (row.at == origin.occurred_at and row.event_order > origin_order))
        and (not enforce or not has_never_labels(ctx.store, row.labels))
    ]
    if not after:
        followup = "原会话此后无新消息"
    else:
        owner_replies = [row for row in after if row.role == "owner"]
        if owner_replies:
            last_owner_at = _format_hhmm(owner_replies[-1].at, ctx.timezone())
            owner_note = f"本人已于 {last_owner_at} 回复" if last_owner_at else "本人已回复"
        else:
            owner_note = "本人未发言"
        tail = []
        for row in after[-2:]:
            ts = _format_hhmm(row.at, ctx.timezone())
            prefix = f"{ts} {row.speaker}" if ts else row.speaker
            tail.append(f"{prefix}「{_compact_snippet(row.text)}」")
        followup = f"原会话此后有 {len(after)} 条新消息（{owner_note}）；最新：{'；'.join(tail)}"
    return item.model_copy(update={"origin_place_key": origin_place, "followup": followup})


def notices(ctx, node, delivery, args):
    enforce = ctx.config.current.gate.enforce_label_levels
    from_node = owned_filter(node, args.from_node, "只能查询本节点发出的本人通知和请示", enforce_labels=enforce)
    rows = ctx.store.recent_owner_sends(from_node=from_node, since=args.since, limit=None)
    by_node, selected = Counter(), []
    for row, item in visible_matches(ctx.store, node, rows, args.query, enforce_labels=enforce):
        if args.topic is not None and item.topic != args.topic:
            continue
        by_node[row.from_node] += 1
        if len(selected) < args.limit:
            selected.append((row, item))
    asks = open_asks(ctx.store, node, from_node=from_node, enforce_labels=enforce)[:args.limit] if args.include_asks else []
    remember_visible(ctx, node, delivery, selected)
    labels = unique(label for _, labels, redacted in asks if not redacted for label in labels)
    if labels:
        remember(ctx, node, delivery, labels)
    place_cache: dict = {}
    enriched = [_attach_notice_followup(ctx, node, item, place_cache) for _, item in selected]
    return ContextNoticesResult(notices=enriched, by_node=dict(by_node),
                                open_asks=[ask for ask, _, _ in asks])


def tasks(ctx, node, args):
    enforce = ctx.config.current.gate.enforce_label_levels
    owner = owned_filter(node, args.owner_node, "只能查询本节点负责的任务", enforce_labels=enforce)
    rows = ctx.store.tasks.list(status=args.status, owner_node=owner, limit=None)
    return TaskListResult(tasks=sorted(
        (task for task in rows if matches_query(args.query, task.id, task.title, task.brief, task.last_note)),
        key=lambda task: (task.updated_at, task.id), reverse=True)[:args.limit])
