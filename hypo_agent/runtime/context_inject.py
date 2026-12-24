"""Build one append-only context snapshot per delivery and session."""
from collections import Counter
from copy import copy
from datetime import datetime, timedelta
from functools import lru_cache
import json
import re
from hypo_agent.realtime import prior_reply, superseded
from hypo_agent.timezones import get_timezone

from hypo_agent.archive.guidance import (
    INLINE_GUIDE_CHARS, distributable, guide_index, match_guides, node_scope_ids, place_tags, private_director_delivery,
)
from hypo_agent.core.conversation import context_message, open_asks, owner_place_visible_to_node
from hypo_agent.core.labels import unique
from hypo_agent.gate.peer_quota import get_image_usage, resolve_requester_key
from hypo_agent.inbox.paired_places import MENTION_WINDOW, merge_paired_history, paired_assistant_place, paired_owner_place
from hypo_agent.judge.background import confirmed_place_facts
from hypo_agent.core.owner_state import current_owner_state
from hypo_agent.schema import AgentError, DeliveryContext, effective_speak_policy
from hypo_agent.store.timeline import MIN_TIME, WATERMARK_OVERLAP, event_place
from hypo_agent.switchboard.state import identify
from hypo_agent.voice_turn import is_voice_turn
from hypo_agent.shared.text_budget import fit_text
from .fact_budget import budget_facts
from .situation import audience_place, recent_situation


OTHER_OWNER = "__owner_other__"
OPEN_ASKS_WM = "__open_asks__"
REFRESHED_FACTS = {"owner_availability", "night_autonomous", "requester_profile", "speaker_profiles", "place_context",
                   "layered_rules", "place_guides", "guide_catalog", "requester", "reply_mode"}


def _resolve_requester_identity(ctx, delivery):
    event = next((event for event in reversed(delivery.events) if event.kind == "message"), None)
    if event is None:
        visited = {delivery.id}
        current = delivery
        for _ in range(8):
            origin_id = current.origin_dlv_id
            if not origin_id or origin_id in visited:
                break
            visited.add(origin_id)
            origin = ctx.store.deliveries.get(origin_id)
            if origin is None:
                break
            if any(event.kind == "message" for event in origin.events):
                return _resolve_requester_identity(ctx, origin)
            current = origin
        if delivery.tags and delivery.tags.from_owner and delivery.reply_place and ctx.is_owner_place(delivery.reply_place):
            return "owner", True, ctx.store.owner_person()
    readonly = getattr(ctx.store, "read_only", False)
    person, owner, _ = identify(ctx, event, fast=readonly) if event else (None, False, False)
    sender = event.sender if event else None
    person_id = delivery.person.person_id if delivery.person else None
    if not person_id and delivery.tags:
        person_id = delivery.tags.person.person_id
    if not person and person_id and not sender:
        person = ctx.store.persons.get(person_id)
    if owner or (person and person.is_owner):
        return "owner", True, person if person and person.is_owner else ctx.store.owner_person()
    channel = next((channel for channel in ctx.config.current.channels.channels
                    if event and channel.id == event.channel_id), None)
    if channel and channel.seen_from == "owner" and sender and sender.account == channel.self_account:
        return "owner", True, ctx.store.owner_person()
    allowed = {entry.strip().casefold() for entry in ctx.config.current.gate.trusted_requesters if entry.strip()}
    candidates = []
    verified_known = bool(
        person and person.confirmed_by_owner and sender and any(
            account.channel_id == event.channel_id and account.account == sender.account
            for account in person.accounts
        )
    )
    if verified_known:
        candidates.extend((person.id, person.name))
    if sender and event.channel_id and sender.account:
        candidates.append(f"{event.channel_id}:{sender.account}")
    is_trusted = any(value and value.strip().casefold() in allowed for value in candidates)
    return ("trusted" if is_trusted else "unknown"), (is_trusted or verified_known), person


def requester_trust(ctx, delivery):
    trust, _, _ = _resolve_requester_identity(ctx, delivery)
    return trust


def requester_known(ctx, delivery) -> bool:
    _, known, _ = _resolve_requester_identity(ctx, delivery)
    return known


def _night_autonomous(ctx, node, facts):
    if node.kind in ("director", "manager"):
        status = ctx.gate.night_autonomous()
        if status["active"]:
            facts["night_autonomous"] = status


def _profile_payload(person):
    payload = {"person_id": person.id, "name": person.name}
    if profile := person.profile:
        for field in ("relationship", "role"):
            if value := getattr(profile, field):
                payload[field] = value
        if profile.interaction_guidance:
            payload["interaction_guidance"] = profile.interaction_guidance
        if profile.interaction_points:
            payload["interaction_points"] = list(profile.interaction_points)
    return payload


_MENTION = re.compile(r"<@!?([^<>\s]+)>|(?<![\w@])@([^\s@<>，。！？、；：,.!?;:]+)")


def _speakers(ctx, node, delivery, requester_id, places, cards):
    store = ctx.store
    audience = min((card.audience_level for card in cards if card and card.place_key == delivery.reply_place),
                   default=0)

    @lru_cache(maxsize=None)
    def by_account(channel_id, account):
        return store.person_by_account(channel_id, account)

    def event_person(event):
        if (not event or event.kind != "message" or event.passive_system or event_place(event) not in places
                or not event.sender or (event.seen_from == "assistant" and event.from_self)):
            return None
        return by_account(event.channel_id, event.sender.account)

    def add(person):
        if person and not person.is_owner and person.id != requester_id:
            candidates.setdefault(person.id, person)

    candidates = {}
    events = {event.id: event for event in delivery.events}
    for event in events.values():
        add(event_person(event))
        if event_place(event) in places and event.reply_to and node.kind != "chat":
            if target := store.resolve_reply_target(event):
                if all(not (rule := ctx.gate.rule_for(label)).never and rule.min_level <= audience
                       for label in target.labels):
                    add(event_person(target.event))
    if context := delivery.context:
        for message in (context.replied_message, *context.recent_messages, *context.later_messages):
            if message and not message.redacted and message.role == "other" and message.evt_id:
                event = events.get(message.evt_id) or store.events.get(message.evt_id)
                add(event_person(event))

    # A textual @ can identify a current-room member when the name is unambiguous.
    members = {member.person_id for card in cards if card and card.kind == "group" and card.profile
               for member in card.profile.key_members}
    names = {}
    accounts = {}
    for person in (*candidates.values(), *(store.persons.get(person_id) for person_id in sorted(members))):
        if person:
            for name in (person.name, *(person.profile.aliases if person.profile else ())):
                names.setdefault(name.casefold(), {})[person.id] = person
            for account in person.accounts:
                accounts[(account.channel_id, account.account)] = person
    for event in events.values():
        if (event.kind != "message" or event.passive_system or event_place(event) not in places
                or (event.seen_from == "assistant" and event.from_self)):
            continue
        for part in event.content:
            for account, name in _MENTION.findall(part.text or ""):
                matches = names.get(name.casefold(), {})
                if target := accounts.get((event.channel_id, account or name)):
                    add(target)
                elif len(matches) == 1:
                    add(next(iter(matches.values())))
    return list(candidates.values())


def _place_context(place_key, place, counterpart, event):
    card = place or counterpart or (event.place if event else None)
    context = {"place_key": place_key, "speak_policy": effective_speak_policy(place)}
    if card:
        context.update(title=card.title, kind=card.kind)
    for field in ("tags", "watch_topics"):
        values = {}
        for source in (place, counterpart):
            for value in getattr(source, field, ()):
                if value := value.strip():
                    values.setdefault(value.casefold(), value)
        if values:
            context[field] = list(values.values())
    for source in (place, counterpart):
        if not source or not source.profile:
            continue
        for field in ("purpose", "tone"):
            if value := getattr(source.profile, field):
                context.setdefault(field, value)
    return context


def _context_facts(ctx, node, delivery, facts, person):
    reply = delivery.reply_place
    paired = (paired_owner_place(ctx, reply) or paired_assistant_place(ctx, reply)) if reply else None
    place = ctx.store.places.get(reply) if reply else None
    counterpart = ctx.store.places.get(paired) if paired and paired != reply else None
    places = {key for key in (reply, paired) if key}
    cards = (place, counterpart)
    event = next((event for event in reversed(delivery.events) if event.kind == "message"), None)
    voice = event and is_voice_turn(event)
    if reply:
        facts["place_context"] = _place_context(reply, place, counterpart, event)
        if delivery.expect == "reply" or delivery.optional_chime_in:
            facts["reply_mode"] = ({"optional": True, "classification": delivery.tags.chime_in}
                                   if delivery.optional_chime_in else {"optional": False})
    if person and node.kind != "chat":
        facts["requester_profile"] = _profile_payload(person)
    elif event and event.sender:
        facts["requester"] = {"name": event.sender.display_name}
    chat_group = node.kind == "chat" and facts.get("place_context", {}).get("kind") == "group"
    speakers = ([] if voice or node.kind == "chat"
                else _speakers(ctx, node, delivery, person.id if person else None, places, cards))
    if speakers:
        facts["speaker_profiles"] = [_profile_payload(speaker) for speaker in speakers]
    people = {speaker.id for speaker in speakers}
    confirmed_sender = (person and person.confirmed_by_owner and event and event.sender
                        and event_place(event) in places and not event.passive_system
                        and not (event.seen_from == "assistant" and event.from_self)
                        and any(account.channel_id == event.channel_id and account.account == event.sender.account
                                for account in person.accounts))
    if person and (not chat_group or confirmed_sender):
        people.add(person.id)
    if node.kind == "chat" and reply not in node.places:
        places, cards, people = set(), (), set()
    rules = []
    private_node_id = private_director_delivery(ctx, node, delivery)
    scope_ids = node_scope_ids(ctx.store, node)
    for guide, scopes in match_guides(ctx, places=places, tags=place_tags(cards), people=people,
                                      node_ids=scope_ids, include_global=True, private_node_id=private_node_id):
        row = guide_index(guide, scopes)
        static = "global" in scopes or any(f"node:{item}" in scopes for item in scope_ids)
        if static and private_node_id and not distributable(ctx, guide):
            static = False  # Bootstrap only carries the reference to a private rule.
        if not static and (body := guide.body or guide.summary) and len(body) <= INLINE_GUIDE_CHARS:
            row["body"] = body
        if not static and guide.parameters and guide.parameters.reply_rules:
            row["hard_rules"] = guide.parameters.reply_rules
        if (delivery.optional_chime_in and guide.parameters and guide.parameters.chime_in
                and any(scope.startswith(("place:", "tag:")) for scope in scopes)):
            row["chime_in"] = guide.parameters.chime_in.model_dump(exclude_none=True)
        rules.append(row)
    if rules:
        facts["layered_rules"] = rules
    _night_autonomous(ctx, node, facts)


def _has_requester(delivery):
    return (any(event.kind == "message" for event in delivery.events) or delivery.person or delivery.origin_dlv_id
            or (delivery.tags and (delivery.tags.from_owner or delivery.tags.person.person_id)))


def _delivery_facts(ctx, node, delivery, identity, saved_facts=None):
    facts = {key: value for key, value in (saved_facts or {}).items() if key not in REFRESHED_FACTS}
    trust, known, person = identity
    if _has_requester(delivery):
        facts["requester_trust"] = trust
        facts["requester_known"] = known
    _context_facts(ctx, node, delivery, facts, person)
    if ctx.config.current.routing.stand_in.enabled and (
            node.kind in ("director", "manager") or (delivery.facts or {}).get("stand_in")):
        facts["owner_availability"] = ctx.gate.owner_availability()
    if saved_facts is None and node.kind in ("director", "manager") and (state := current_owner_state(ctx)):
        facts["owner_state"] = state
    return facts


def delivery_facts(ctx, node, delivery):
    identity = _resolve_requester_identity(ctx, delivery) if _has_requester(delivery) else ("unknown", False, None)
    return budget_facts(ctx, delivery, _delivery_facts(ctx, node, delivery, identity))


def with_delivery_facts(ctx, node, delivery, *, publish=False):
    snapshot = load_snapshot(ctx.store, delivery.id)
    saved_facts = snapshot.get("delivery_facts", snapshot.get("proactive_facts")) if snapshot else None
    identity = _resolve_requester_identity(ctx, delivery)
    trust, known, _ = identity
    facts = _delivery_facts(ctx, node, delivery, identity, saved_facts)
    if trust != "owner":
        facts = {**facts, "requester_trust": trust, "requester_known": known}
        batch = ctx.store.batches.get(delivery.trace_id)
        if ctx.behavior.enabled("peer_quota", batch.config_version if batch else None):
            try:
                used, limit = get_image_usage(ctx, resolve_requester_key(ctx, delivery))
            except ValueError:
                pass  # The render hook audits corrupt quota state.
            else:
                facts["peer_quota"] = {"image_used_today": used, "image_daily_limit": limit,
                                       "image_remaining": max(0, limit - used)}
    elif node.kind == "chat" or "requester_trust" in facts:
        facts = {**facts, "requester_trust": trust, "requester_known": known}
    original = delivery.facts or {}
    if not facts and not original.keys() & REFRESHED_FACTS:
        return delivery
    merged = {key: value for key, value in original.items() if key not in REFRESHED_FACTS}
    merged.update(facts)
    if "worker_reports" in facts:
        merged.pop("task_report", None)  # 第一项已包含在合并摘要里。
    return delivery.model_copy(update={"facts": budget_facts(ctx, delivery, merged, publish=publish)})


def attach_prior_reply(self, batch, delivery, event):
    if delivery.expect != "reply" or delivery.reply_place != batch.place_key:
        return delivery
    ctx = self.ctx
    node = ctx.store.nodes.require(delivery.node_id)
    place = ctx.store.places.get(batch.place_key)

    def visible(row):
        if ctx.is_owner_place(batch.place_key):
            return owner_place_visible_to_node(node, row, {event.id}, enforce_labels=True) and not any(
                ctx.gate.rule_for(label).never for label in row.labels)
        return all(not (rule := ctx.gate.rule_for(label)).never and rule.min_level <= (place.audience_level if place else 0)
                   for label in row.labels)

    if prior := prior_reply(ctx, batch, event, visible=visible):
        send = ctx.store.sends.require(prior["snd_id"])
        if send.labels:
            ctx.store.append_delivery_labels(delivery.id, send.labels)
        return delivery.model_copy(update={"facts": {**(delivery.facts or {}), "prior_reply": prior}})
    return delivery


def peer_image_remaining(self, dlv_id):
    delivery = self.ctx.store.deliveries.require(dlv_id)
    requester = resolve_requester_key(self.ctx, delivery)
    if requester is None:
        return None
    used, limit = get_image_usage(self.ctx, requester)
    return max(0, limit - used)


async def render_behavior(ctx, node, delivery):
    key = f"behavior:render:{delivery.id}"
    row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    fragments = None
    if row:
        try:
            fragments = json.loads(row[0])
        except ValueError:
            pass
        if not isinstance(fragments, dict):
            fragments = None
            ctx.behavior.effect("host", "before_context_render", ctx.behavior.delivery_meta(delivery),
                                "fault", "invalid_render_cache")
    if fragments is None:
        fragments = await ctx.behavior.before_context_render(ctx.behavior.render_view(node, delivery))
        ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, json.dumps(fragments)))
    if fragments:
        return delivery.model_copy(update={"facts": {**(delivery.facts or {}), "behavior": fragments}})
    return delivery


def asks_fingerprint(asks):
    return json.dumps([(ask.ask_id, ask.code, ask.urgency, redacted)
                       for ask, _, redacted in asks], ensure_ascii=False)


def relevant_events(delivery, paired_owner=None):
    places = {place for place in (delivery.reply_place, paired_owner) if place}
    return [event for event in delivery.events if event.kind == "message" and event_place(event) in places]


def sent_by_session(store, row, node_id, session_ref):
    if row.from_node != node_id or not row.send.dlv_id:
        return False
    origin_ref = store.get_send_session(row.snd_id)
    if origin_ref:
        return origin_ref == session_ref
    dlv_id = row.send.dlv_id
    snapshot = load_snapshot(store, dlv_id)
    if snapshot:
        return snapshot["ref"] == session_ref
    return False


def clip(text, limit, how="context.messages"):
    """Fit one oversized item with an explicit marker; whole-item selection happens in Budget."""
    return fit_text(text, limit, how=how)


def omitted_summary(rows, owner_place, zone=None):
    if not rows:
        return None
    if owner_place:
        counts = Counter(" / ".join(filter(None, (row.from_node_name, "请示" if row.ask_id else row.topic)))
                         or row.speaker for row in rows)
        tool = "context.messages 或 context.notices"
    else:
        counts = Counter(f"{row.at.astimezone(zone or get_timezone()):%m-%d %H}:00 {row.speaker}" if row.at else row.speaker
                         for row in rows)
        tool = "context.messages"
    top = counts.most_common(8)
    groups = "、".join(f"{name} {count} 条" for name, count in top)
    more = f"等 {len(counts)} 类" if len(counts) > len(top) else ""
    return f"较早前文共 {len(rows)} 条，主要包括 {groups}{more}。可用 {tool} 检索。"


class Budget:
    def __init__(self, max_chars, mode):
        self.max_chars = max_chars
        self.context = DeliveryContext(mode=mode)
        self.size = len(self.context.model_dump_json())

    def fits(self):
        return len(self.context.model_dump_json()) <= self.max_chars

    def add(self, field, item):
        current = getattr(self.context, field)
        # Each of these fields is omitted until its first item. Subsequent list items cost one comma.
        field_prefix = len(field) + len(',"":')
        if isinstance(current, list):
            overhead = 1 if current else field_prefix + len("[]")
        else:
            overhead = field_prefix
        encoded = json.dumps(item, ensure_ascii=False) if isinstance(item, str) else item.model_dump_json()
        size = self.size + overhead + len(encoded)
        if size > self.max_chars:
            return False
        if isinstance(current, list):
            current.append(item)
        else:
            setattr(self.context, field, item)
        self.size = size
        return True

    def note_omission(self, count, summary):
        """Record skipped rows within the size budget: full note, else count only, else nothing."""
        for value, text in ((count, summary), (count, None), (0, None)):
            self.context.omitted_count, self.context.omitted_summary = value, text
            if self.fits():
                break
        self.size = len(self.context.model_dump_json())

    def omissions(self, rows, owner_place, zone=None, *, partial=False):
        self.context.omitted_count = len(rows)
        self.context.omitted_summary = (f"至少还有 {len(rows)} 条较早前文，可用 context.messages 检索。"
                                        if partial else omitted_summary(rows, owner_place, zone))
        if self.fits():
            self.size = len(self.context.model_dump_json())
            return True
        self.context.omitted_summary = None
        self.context.omitted_count = 0
        return False


def place_facts(ctx, delivery, events, place=None):
    if not events:
        return ()
    anchor = max(events, key=lambda event: event.occurred_at)
    if not anchor.place or anchor.place.kind != "group":
        return ()
    before = min(event.occurred_at for event in events)
    return confirmed_place_facts(ctx, place or delivery.reply_place, before, ctx.store.account_names(), at=ctx.now())


def origin_anchor(ctx, delivery):
    """For an event-less note, find the original conversation messages it reports back on.

    Worker reports, ask answers, failure notes and recovered sends carry origin_dlv_id; a
    group confirmation carries its events but no reply place. Returns (place, events, origin).
    """
    seen, current = set(), delivery
    if not delivery.events and not delivery.origin_dlv_id and (delivery.facts or {}).get("tsk_id"):
        from hypo_agent.shared.provenance import _worker_origin_id
        task = ctx.store.tasks.get(delivery.facts["tsk_id"])
        origin_id = _worker_origin_id(ctx, task) if task else None
        current = ctx.store.deliveries.get(origin_id) if origin_id else None
    while current is not None and current.id not in seen and len(seen) < 8:
        seen.add(current.id)
        messages = [event for event in current.events if event.kind == "message" and event_place(event)]
        if messages:
            place = delivery.reply_place or current.reply_place or event_place(messages[-1])
            paired = paired_owner_place(ctx, place) if place else None
            anchors = [event for event in messages if event_place(event) in {place, paired}]
            if anchors:
                return place, anchors, None if current is delivery else current
            return None, [], None
        current = ctx.store.deliveries.get(current.origin_dlv_id) if current.origin_dlv_id else None
    return None, [], None


def fill_backlog(budget, newest, remaining, limit, add):
    """Trade half of the newest rows for the oldest unread ones; return the contiguous time floor.

    `newest` holds (row, message) newest first and `remaining` the unread rows oldest first.
    The oldest unread row takes priority over the newest ones (with a single slot it gets that slot),
    so the floor advances every turn. Returns None when not even the oldest row fits; the caller then
    keeps the previous floor instead of skipping past unread rows.
    """
    keep = limit // 2

    def drop_newest():
        row, message = newest.pop()
        budget.context.recent_messages.remove(message)
        remaining.append(row)
        remaining.sort(key=lambda item: item.order)
        budget.size = len(budget.context.model_dump_json())

    while len(newest) > keep:
        drop_newest()
    oldest = []
    while remaining and len(newest) + len(oldest) < limit:
        if add(remaining[0], oldest):
            remaining.pop(0)
            continue
        if oldest or not newest:
            break
        drop_newest()
    newest.extend(oldest)
    shown = [row.at for row, _ in oldest if row.at]
    return max(shown) if shown else None


def make_context(ctx, node, delivery, ref, events, *, place=None, origin=None):
    store, cfg = ctx.store, ctx.config.current.runtime
    place = place or delivery.reply_place
    owner_place = ctx.is_owner_place(place)
    owner_direct = owner_place and node.kind == "director"
    anchor = max(events, key=lambda event: event.occurred_at)
    watermark = store.context_watermark(ref, place)
    other_watermark = store.context_watermark(ref, OTHER_OWNER)
    asks_watermark = store.context_watermark(ref, OPEN_ASKS_WM) if owner_direct else None
    limit = cfg.context_delta_max_messages if watermark else cfg.context_max_messages
    after = (watermark.at - WATERMARK_OVERLAP if watermark and watermark.at else
             anchor.occurred_at - timedelta(hours=cfg.context_window_hours))
    seen = watermark.keys if watermark else ()
    if owner_direct and other_watermark:
        seen = (*seen, *other_watermark.keys)
    delivered_evt_ids = set()
    if owner_place and node.kind != "director":
        rows = store.db.execute("""SELECT json_extract(e.value,'$.id')
            FROM deliveries d JOIN json_each(d.data,'$.events') e
            WHERE json_extract(d.data,'$.node_id') = ?
              AND json_extract(d.data,'$.status') IN ('submitted', 'finished', 'failed')""", (node.id,))
        delivered_evt_ids = {r[0] for r in rows if r[0]}
        if origin is None or origin.node_id == node.id:
            delivered_evt_ids.update(event.id for event in events)
    enforce_labels = ctx.config.current.gate.enforce_label_levels
    paired_owner = (paired_owner_place(ctx, place)
                    if not owner_place and anchor.place and anchor.place.kind == "group" else None)
    filter_watermark = paired_owner and watermark
    history_after = after - MENTION_WINDOW if filter_watermark else after
    current_ids = [event.id for event in events]

    def visible_in_place(row):
        if owner_place:
            return owner_place_visible_to_node(node, row, delivered_evt_ids, enforce_labels=enforce_labels)
        return not row.send or row.send.kind == "say"

    seen_set = set(seen)

    def window(key, *, later=False, mirror=False):
        floor = after if mirror else history_after
        skip = () if later or (filter_watermark and not mirror) else seen
        slots = cfg.context_delta_max_messages if later else limit

        def eligible(row):
            if not mirror and not visible_in_place(row):
                return False
            if not later and filter_watermark and (row.at < after or seen_set.intersection(row.keys)):
                return False
            return not ((later or watermark) and row.send and sent_by_session(store, row, node.id, ref))

        def edge(oldest):
            rows, reference = [], []
            for page, more in store.injection_pages(key, anchor, floor, later=later, oldest=oldest,
                                                    exclude=current_ids, seen=skip):
                if paired_owner and not mirror and not later:
                    reference.extend(page)
                rows.extend(row for row in page if eligible(row))
                if len(rows) > slots:
                    return rows, reference, more
            return rows, reference, False

        rows, reference, more = edge(False)
        if watermark and more and not later:
            first, older_reference, _ = edge(True)
            reference.extend(older_reference)
            rows.extend(first)
        unique_rows = {row.cursor_key: row for row in rows}
        return sorted(unique_rows.values(), key=lambda row: row.order), reference, more

    history, reference_rows, partial = window(place)
    after_rows, _, _ = window(place, later=True)
    if paired_owner:
        owner_rows, _, more = window(paired_owner, mirror=True)
        partial |= more
        history = merge_paired_history(ctx, events, history, owner_rows, assistant_place=place,
                                       enforce_labels=enforce_labels, reference_rows=reference_rows)
        owner_after, _, _ = window(paired_owner, later=True, mirror=True)
        after_rows = merge_paired_history(ctx, events, after_rows, owner_after,
                                          assistant_place=place, enforce_labels=enforce_labels)
    budget = Budget(cfg.context_max_chars, "delta" if watermark else "window")
    visible = []
    later_visible = []

    def add_message(field, row, *, records=visible):
        message = context_message(store, node, row, enforce_labels=enforce_labels)
        message.text = clip(message.text, cfg.context_item_max_chars)
        if not budget.add(field, message):
            return False
        records.append((row, message))
        return True

    origin_visible = []
    if origin is not None:
        # 回告对应的原话：供核对原问题，不是新的指令或授权。
        for row in store.search_timeline(evt_ids=current_ids, limit=len(current_ids)):
            if visible_in_place(row):
                add_message("origin_messages", row, records=origin_visible)
        budget.context.origin_messages.sort(key=lambda message: message.at or MIN_TIME)

    for event in sorted(events, key=lambda event: event.occurred_at, reverse=True):
        target = store.resolve_reply_target(event)
        if target and visible_in_place(target):
            add_message("replied_message", target)
            break

    reply = budget.context.replied_message
    if reply:
        reply_keys = {reply.evt_id, reply.snd_id} - {None}
        history = [row for row in history if reply_keys.isdisjoint(row.keys)]
        after_rows = [row for row in after_rows if reply_keys.isdisjoint(row.keys)]

    for row in reversed(after_rows):
        if len(later_visible) >= cfg.context_delta_max_messages:
            break
        if not add_message("later_messages", row, records=later_visible):
            break
    budget.context.later_messages.reverse()

    remaining = list(history)
    recent_visible = []
    if limit and remaining and add_message("recent_messages", remaining[-1], records=recent_visible):
        remaining.pop()

    # Use the first half of the budget for local context before adding open_asks.
    recent_budget = max(cfg.context_max_chars // 2, 1000)
    if budget.context.recent_messages:
        while remaining and len(budget.context.recent_messages) < limit:
            if budget.size >= recent_budget:
                break
            if not add_message("recent_messages", remaining[-1], records=recent_visible):
                break
            remaining.pop()

    for fact in place_facts(ctx, delivery, events, place):
        if not budget.add("place_facts", fact):
            break

    asks_fp = None
    ask_read_labels = []
    if owner_direct:
        current_asks = open_asks(store, node, enforce_labels=enforce_labels)[:15]
        fingerprint = asks_fingerprint(current_asks)
        if not (watermark and asks_watermark and asks_watermark.keys == (fingerprint,)):
            for ask, labels, redacted in current_asks:
                ask.question = clip(ask.question, cfg.context_item_max_chars)
                ask.options = [clip(option, cfg.context_item_max_chars) for option in ask.options]
                if budget.add("open_asks", ask) and not redacted:
                    ask_read_labels.extend(labels)
            if len(budget.context.open_asks) == len(current_asks):
                asks_fp = fingerprint

    if budget.context.recent_messages:
        while remaining and len(budget.context.recent_messages) < limit:
            if not add_message("recent_messages", remaining[-1], records=recent_visible):
                break
            remaining.pop()
    backlog_floor = None
    if watermark and remaining and limit:
        # 增量放不下全部未读：一半名额留给最新消息，另一半从最早未读按时间连续补，水位只推进到连续补齐处。
        backlog_floor = fill_backlog(budget, recent_visible, remaining, limit,
                                     lambda row, records: add_message("recent_messages", row, records=records))
        unread = [row for row in remaining if row.at]
        if unread:
            first = min(row.at for row in unread)
            budget.note_omission(len(remaining),
                f"上次之后{'至少' if partial else ''}还有 {len(remaining)} 条未读消息因篇幅未展开"
                f"（{first.astimezone(ctx.timezone()):%m-%d %H:%M} 起），之后几轮会按时间顺序补上；"
                "如与本次有关，先用 context.messages 查看。")
    elif not budget.omissions(remaining, owner_direct, ctx.timezone(), partial=partial):
        if len(budget.context.recent_messages) > 1:
            budget.context.recent_messages.pop()
            row, _ = recent_visible.pop()
            remaining.append(row)
            budget.size = len(budget.context.model_dump_json())
            budget.omissions(remaining, owner_direct, ctx.timezone(), partial=partial)
        if not budget.context.omitted_summary:
            budget.context.omitted_count = len(remaining)
            if budget.fits():
                budget.size = len(budget.context.model_dump_json())
            else:
                budget.context.omitted_count = 0
    budget.context.recent_messages.sort(key=lambda message: message.at or MIN_TIME)
    visible.extend(recent_visible)

    if owner_direct:
        since = ctx.now() - timedelta(hours=24)
        for row in store.iter_owner_notices(since, place):
            if not row.place_key or row.place_key == place:
                continue
            if other_watermark and row.snd_id in other_watermark.keys:
                continue
            place_watermark = store.context_watermark(ref, row.place_key)
            if place_watermark and (row.snd_id in place_watermark.keys
                    or (place_watermark.at and row.at and row.at <= place_watermark.at - WATERMARK_OVERLAP)):
                continue
            if sent_by_session(store, row, node.id, ref):
                continue
            add_message("other_owner_notices", row)
            if len(budget.context.other_owner_notices) == 5:
                break

    labels = unique([*ask_read_labels,
                     *(label for row, message in [*visible, *later_visible, *origin_visible]
                       if not message.redacted for label in row.labels)])
    # Keep post-anchor rows eligible for a later turn's delta.
    local = [(row.at, row.keys) for row, _ in visible if row.place_key in (place, paired_owner)]
    local.extend((event.occurred_at, (event.id,)) for event in events)
    others = [(message.at, (message.snd_id,)) for message in budget.context.other_owner_notices]
    advances = {place: watermark_data(local)}
    if backlog_floor is not None:
        advances[place]["at"] = backlog_floor.isoformat()
    elif watermark and remaining:
        # 一条最早未读都放不下：时间水位原地不动，只登记已展示的编号，不越过未读。
        advances[place]["at"] = watermark.at.isoformat() if watermark.at else None
    if others:
        advances[OTHER_OWNER] = watermark_data(others)
    if owner_direct and asks_fp is not None:
        advances[OPEN_ASKS_WM] = {"at": ctx.now().isoformat(), "keys": [asks_fp], "replace": True}
    return budget.context, advances, labels


def watermark_data(items):
    items = sorted(items, key=lambda item: item[0] or MIN_TIME)
    latest = items[-1][0] if items else None
    return {"at": latest.isoformat() if latest else None, "keys": [key for _, keys in items for key in keys]}


def load_snapshot(store, dlv_id):
    row = store.db.execute("SELECT value FROM meta WHERE key=?", (f"ctx_delivery:{dlv_id}",)).fetchone()
    return json.loads(row[0]) if row else None


def prepare_context(ctx, node, delivery, ref):
    snapshot, labels = _context_candidate(ctx, node, delivery, ref)
    save_context(ctx.store, delivery.id, snapshot, labels)


def save_context(store, delivery_id, snapshot, labels):
    if labels:
        store.append_delivery_labels(delivery_id, labels)
    if snapshot is not None:
        store.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
                         (f"ctx_delivery:{delivery_id}", snapshot))


def visibility_revision(store):
    # A rule, binding or attachment changed while the reader held an older
    # snapshot. Retry on the next worker pass instead of submitting stale text.
    return tuple(store.cache_revision(table) for table in ("rules", "persons", "places", "files", "guides"))


async def read_context(ctx, node, delivery, ref):
    candidate = delivery.model_copy(deep=True)

    def read(db):
        db.execute("BEGIN")
        reader = copy(ctx)
        reader.store = ctx.store.readonly_snapshot(db)
        reader.config = copy(ctx.config)
        reader.config.store = reader.store
        reader.gate = copy(ctx.gate)
        reader.gate.ctx = reader
        snapshot, labels = _context_candidate(reader, node, candidate, ref)
        return candidate.context, snapshot, labels, visibility_revision(reader.store)

    return await ctx.store.run_readonly(read)


def _ready_reports(ctx, node, delivery):
    """一个节点一次只提交一轮。把当下同一会话的回告固定在本轮上下文快照里。"""
    if (node.kind != "director" or ctx.nodes.is_lane(node) or delivery.expect != "note"
            or (delivery.facts or {}).get("type") != "worker_report" or not delivery.facts.get("tsk_id")):
        return []
    place = audience_place(ctx, delivery)
    if place and place.startswith("comms:"):
        return []  # 每个通信请求有独立的答复通道。
    notes = [delivery]
    routing = ("origin_from_owner", "owner_private_place", "report_to_owner")
    for other in ctx.store.deliveries.list(node_id=node.id, status="queued", expect="note", limit=None):
        facts = other.facts or {}
        if (other.id != delivery.id and facts.get("type") == "worker_report" and facts.get("tsk_id")
                and all(facts.get(key) == delivery.facts.get(key) for key in routing)
                and audience_place(ctx, other) == place and not superseded(ctx, other.trace_id)):
            notes.append(other)
    if len(notes) == 1:
        return []
    tasks = ctx.store.tasks.get_many(note.facts["tsk_id"] for note in notes)
    reports = []
    for note in notes:
        facts = note.facts
        task = tasks.get(facts["tsk_id"])
        report = facts.get("task_report") or {}
        reports.append({"dlv_id": note.id, "trace_id": note.trace_id, "tsk_id": facts["tsk_id"],
                        "origin_evt_ids": facts.get("origin_evt_ids", []),
                        "title": fit_text(task.title, 60) if task else "",
                        "result": report.get("result"), "summary": fit_text(report.get("summary"), 300),
                        "report_rel_path": facts.get("report_rel_path")})
    return reports


def _context_candidate(ctx, node, delivery, ref):
    previous = load_snapshot(ctx.store, delivery.id)
    allowed = (ctx.config.current.runtime.context_injection_enabled
               and (node.kind != "chat" or delivery.reply_place in node.places))
    if previous and previous["ref"] == ref:
        if delivery.context and delivery.context.place_facts:
            paired_owner = paired_owner_place(ctx, delivery.reply_place) if allowed and delivery.reply_place else None
            events = relevant_events(delivery, paired_owner=paired_owner) if allowed else ()
            current = set(place_facts(ctx, delivery, events))
            delivery.context.place_facts = [fact for fact in delivery.context.place_facts if fact in current]
        return None, []
    delivery.context = None
    advances, labels = {}, []
    paired_owner = paired_owner_place(ctx, delivery.reply_place) if delivery.reply_place else None
    events = relevant_events(delivery, paired_owner=paired_owner)
    place, origin = delivery.reply_place, None
    if not events and ctx.config.current.runtime.context_injection_enabled:
        place, events, origin = origin_anchor(ctx, delivery)
        allowed = bool(events) and (node.kind != "chat" or place in node.places)
    if allowed and events:
        delivery.context, advances, labels = make_context(ctx, node, delivery, ref, events,
                                                          place=place, origin=origin)
    facts = delivery_facts(ctx, node, delivery)
    if reports := _ready_reports(ctx, node, delivery):
        facts["worker_reports"] = reports
    situation, situation_labels = recent_situation(ctx, node, delivery)
    if situation:
        facts = budget_facts(ctx, delivery, {**facts, "recent_situation": situation})
        if situation_labels and "recent_situation" in facts:
            labels = [*labels, *situation_labels]
    return json.dumps({"ref": ref, "advances": advances, "delivery_facts": facts}, ensure_ascii=False), labels


def confirm_context(store, dlv_id, ref):
    snapshot = load_snapshot(store, dlv_id)
    if not snapshot or snapshot["ref"] != ref or not snapshot["advances"]:
        return
    with store.transaction():
        for place, data in snapshot["advances"].items():
            at = datetime.fromisoformat(data["at"]) if data["at"] else None
            store.advance_context_watermark(ref, place, at, data["keys"], replace=bool(data.get("replace")))
        snapshot["advances"] = {}
        store.db.execute("UPDATE meta SET value=? WHERE key=?",
                         (json.dumps(snapshot), f"ctx_delivery:{dlv_id}"))


GENERATION_PREFIX = "ctx_generation:"


async def reset_on_generation_change(ctx, backend, node, delivery, ref):
    """When the host replaced the model's underlying conversation, drop this ref's watermarks.

    Deltas assume the model still remembers earlier turns. After a silent rebuild it does not,
    so the next context must be a full window again.
    """
    warm = getattr(backend, "warm", None)
    if warm is None or not ref:
        return None
    try:
        generation = await warm(ref)
    except AgentError:
        return None
    if generation is None:
        return None
    key = GENERATION_PREFIX + ref
    row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    previous = int(row[0]) if row else None
    if previous == generation:
        return generation
    pattern = f"ctx_wm:{_glob_escape(ref)}:*"
    with ctx.store.transaction():
        # 旧库可能已有水位却没记过代次：无法证明模型还记得那些消息，同样按重建处理。
        stale = previous is not None or ctx.store.db.execute(
            "SELECT 1 FROM meta WHERE key GLOB ? LIMIT 1", (pattern,)).fetchone() is not None
        if stale:
            removed = ctx.store.db.execute("DELETE FROM meta WHERE key GLOB ?", (pattern,)).rowcount
            snapshot = load_snapshot(ctx.store, delivery.id)
            if snapshot and snapshot["ref"] == ref:
                ctx.store.db.execute("DELETE FROM meta WHERE key=?", (f"ctx_delivery:{delivery.id}",))
            ctx.log(delivery.trace_id, "D4", "error", "底层会话已重建，模型记忆丢失，改为重新注入完整上下文",
                    outcome="failed", refs={"dlv_id": delivery.id, "node_id": node.id},
                    detail={"reason": "session_generation_changed", "ref": ref,
                            "previous_generation": previous, "generation": generation,
                            "watermarks_cleared": removed})
        ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, str(generation)))
    return generation


def _glob_escape(text):
    return re.sub(r"([*?\[])", r"[\1]", text)
