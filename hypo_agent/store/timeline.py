"""Reading views over received messages and confirmed sends."""
from __future__ import annotations

from collections import defaultdict
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import partial
from heapq import merge
from itertools import groupby, islice
import json
from typing import Literal

from .labels import TimelineAttachments, ask_labels, event_labels, unique
from hypo_agent.schema import Content, Enrich, Event, Label, Model, Place, Sender, SendRequest, Time


ECHO_WINDOW = timedelta(seconds=180)
LEGACY_RECEIPT_WINDOW = timedelta(days=7)
REPLY_LOOKBACK = timedelta(days=30)
WATERMARK_OVERLAP = timedelta(seconds=5)
MIN_TIME = datetime.min.replace(tzinfo=timezone.utc)
ASK_NOTICE_PREFIX = "gate:ask_notice:"
SEND_BASE_PLACE = "coalesce(nullif(route.value, ''), json_extract(s.data,'$.target.place'))"
OWNER_SEND = """(json_extract(s.data,'$.target.owner_tier') IS NOT NULL
    OR json_extract(s.data,'$.target.person_id') = ?
    OR substr(p.place, 1, 8) = 'console:'
    OR EXISTS (SELECT 1 FROM json_each(?) WHERE value IN (p.base_place, p.place)))"""
SEND_TOPIC = "json_extract(topic.value,'$.topic')"
RECEIPT_TAIL_LENGTH = 6
SEND_RECEIPT = "json_extract(s.data,'$.channel_message_id')"
SEND_RECEIPT_TAIL = f"substr({SEND_RECEIPT}, -{RECEIPT_TAIL_LENGTH})"
SEND_WITH_RECEIPT = f"json_extract(s.data,'$.status') = 'sent' AND {SEND_RECEIPT} IS NOT NULL"
SEND_PLACE = f"""CASE WHEN {SEND_BASE_PLACE} GLOB 'tg:*'
    AND instr(substr({SEND_BASE_PLACE}, 4), ':') = 0
    AND coalesce(json_extract(topic.value,'$.place_key'), {SEND_BASE_PLACE}) = {SEND_BASE_PLACE}
    AND json_type(topic.value,'$.topic') IN ('integer', 'text')
    AND {SEND_TOPIC} NOT GLOB '*[^0-9]*' AND ltrim({SEND_TOPIC}, '0') <> ''
    THEN {SEND_BASE_PLACE} || ':' || ltrim({SEND_TOPIC}, '0') ELSE {SEND_BASE_PLACE} END"""
EVENT_TIME = "julianday(json_extract(data,'$.occurred_at'))"
EVENT_RECEIPT = "json_extract(data,'$.dedup_key')"
EVENT_RECEIPT_TAIL = f"substr({EVENT_RECEIPT}, -{RECEIPT_TAIL_LENGTH})"
ASSISTANT_ECHO = "json_extract(data,'$.seen_from') = 'assistant' AND json_extract(data,'$.from_self') = 1"
SEND_TIME = """coalesce(
    (SELECT json_extract(j.data,'$.at') FROM journal j
     WHERE json_extract(j.data,'$.refs.snd_id') = +s.id
       AND json_extract(j.data,'$.module') = 'A4'
       AND json_extract(j.data,'$.action') = 'send' AND json_extract(j.data,'$.outcome') = 'ok'
     ORDER BY rowid DESC LIMIT 1),
    (SELECT value FROM meta m WHERE m.key = 'send_time_a4:' || s.id),
    (SELECT json_extract(j.data,'$.at') FROM journal j
     WHERE json_extract(j.data,'$.refs.snd_id') = +s.id
       AND json_extract(j.data,'$.module') = 'E4'
     ORDER BY rowid DESC LIMIT 1),
    (SELECT value FROM meta m WHERE m.key = 'send_time_e4:' || s.id))"""


def event_place(event):
    return f"{event.channel_id}:{event.place.id}" if event.channel_id and event.place else None


def matches_query(query, *parts):
    searchable = " ".join(part for part in parts if part).casefold()
    return all(word in searchable for word in query.casefold().split())


def text_parts(parts):
    return "\n".join(part.text or ("[附件]" if part.type != "text" else "")
                     for part in parts if part.text or part.type != "text")


def normalized_body(message):
    if isinstance(message, _PairMessage):
        return message.body
    return "\n".join(part.text for part in message.content if part.type == "text" and part.text).strip()


def _bare_qq_reference(event):
    # QQNT receipts are shard:generation:local. A bare inner/element id has no suffix semantics.
    return bool(":" not in event.reply_to and event.place and event.place.id.startswith(("group:", "c2c:"))
                and event.dedup_key.startswith((f"{event.channel_id}:group:", f"{event.channel_id}:c2c:")))


def message_id_matches(dedup_key, message_id):
    return bool(message_id and (dedup_key == message_id or dedup_key.endswith(":" + message_id)))


def reference_keys(dedup_key):
    return [dedup_key, *(dedup_key[i + 1:] for i, char in enumerate(dedup_key) if char == ":")]


def short_receipt_predicate(receipt_expression, width):
    return f"substr({receipt_expression}, -{width}, 1) = ':'"


def _receipt_suffix(receipt_expression, tail_expression, ref):
    suffix = ":" + ref
    width = len(suffix)
    if width < RECEIPT_TAIL_LENGTH:
        return (f"substr({receipt_expression}, -{width}) = ? AND {short_receipt_predicate(receipt_expression, width)}",
                (suffix,))
    match = f"substr({receipt_expression}, -length(?)) = ?"
    return f"{tail_expression} = ? AND {match}", (suffix[-RECEIPT_TAIL_LENGTH:], suffix, suffix)


@dataclass
class TimelineItem:
    at: datetime | None
    place_key: str | None
    role: Literal["owner", "assistant", "other"]
    speaker: str
    text: str
    event: Event | _MessageEvent | None = None
    send: SendRequest | None = None
    from_node_name: str | None = None
    topic: str | None = None
    source_refs: list[str] = field(default_factory=list)
    labels: list[Label] = field(default_factory=list)
    ask_id: str | None = None
    ask_code: int | None = None
    event_order: int = 0
    owner_node: str | None = None
    mirror_event: Event | _MessageEvent | None = None

    @property
    def evt_id(self):
        return self.event.id if self.event else None

    @property
    def snd_id(self):
        return self.send.id if self.send else None

    @property
    def from_node(self):
        return self.owner_node or (self.send.from_node if self.send else None)

    @property
    def cursor_key(self):
        return self.snd_id or self.evt_id

    @property
    def keys(self):
        return tuple(key for key in (self.evt_id, self.snd_id, self.mirror_event.id if self.mirror_event else None) if key)

    @property
    def order(self):
        return self.at or MIN_TIME, self.event_order, self.cursor_key


@dataclass
class ContextWatermark:
    at: datetime | None = None
    keys: tuple[str, ...] = ()


class _MessageEvent(Model):
    bat_id: str | None = None
    id: str
    dedup_key: str
    occurred_at: Time
    channel_id: str
    place: Place
    seen_from: str | None
    from_self: bool | None
    sender: Sender | None
    reply_to: str | None
    content: list[Content]
    enrich: Enrich
    passive_system: bool


@dataclass(slots=True)
class _PairMessage:
    id: str
    body: str
    dedup_key: str = ""
    channel_message_id: str | None = None
    bat_id: str | None = None


def pair_text(raw):
    parts = json.loads(raw or "[]")
    body = "\n".join(part["text"] for part in parts if part["type"] == "text" and part.get("text")).strip()
    text = "\n".join(part.get("text") or "[附件]" for part in parts if part.get("text") or part["type"] != "text")
    return body, text


@dataclass(slots=True)
class _MessageKey:
    evt_id: str
    place_key: str
    at: datetime
    event_order: int

    # Only ordinary events can use this projection. The owner-place check
    # needs to distinguish them from assistant echoes and confirmed sends.
    role = 'other'
    send = None

    @property
    def order(self):
        return self.at, self.event_order, self.evt_id


_MESSAGE_FIELDS = ", ".join(f"'{key}', json_extract(data,'$.{key}')" for key in _MessageEvent.model_fields
                            if key not in {'content', 'enrich', 'passive_system'})
_MESSAGE_JSON = f"""json_object({_MESSAGE_FIELDS},
    'content', coalesce(json_extract(data,'$.content'), json('[]')),
    'enrich', coalesce(json_extract(data,'$.enrich'), json('{{}}')),
    'passive_system', coalesce(json_extract(data,'$.passive_system'), 0))"""


def _event_item(event, order, accounts):
    person = accounts.get((event.channel_id, event.sender.account)) if event.sender else None
    assistant = event.seen_from == "assistant" and event.from_self
    owner = event.channel_id == "console" or bool(person and person.is_owner) or (
        event.seen_from == "owner" and event.from_self)
    role = "assistant" if assistant else "owner" if owner else "other"
    display = event.sender.display_name.strip() if event.sender else ""
    if event.sender and display == event.sender.account:
        display = ""
    speaker = "助手" if assistant else "本人" if owner else (person.name if person else display) or "未登记的人"
    text = text_parts(event.content)
    transcript = event.enrich.transcript
    if transcript and transcript.status == "ok" and transcript.text:
        text = "\n".join(filter(None, (text, transcript.text)))
    return TimelineItem(event.occurred_at, event_place(event), role, speaker, text, event=event, event_order=order)


def merge_echoes(events, sends):
    echoes = [row for row in events if row.role == "assistant"]
    by_receipt = defaultdict(list)
    for echo in echoes:
        for key in reference_keys(echo.event.dedup_key):
            by_receipt[echo.place_key, key].append(echo)
    paired = set()

    def attach(send, echo):
        paired.add(echo.evt_id)
        send.event, send.event_order = echo.event, echo.event_order
        if send.at is None:
            send.at = echo.at
        send.labels = unique([*send.labels, *echo.labels])

    for send in sends:
        if send.send.channel_message_id:
            candidates = (row for row in by_receipt[send.place_key, send.send.channel_message_id]
                          if row.evt_id not in paired)
            echo = min(candidates, key=lambda row: (abs(row.at - send.at) if send.at else timedelta(),
                                                   row.order), default=None)
            if echo:
                attach(send, echo)

    by_text = defaultdict(list)
    for row in sorted(echoes, key=lambda row: row.order):
        if row.evt_id not in paired and (body := normalized_body(row.event)):
            by_text[row.place_key, body].append(row)
    matches = []
    for send in sends:
        if send.event or not send.at or not (body := normalized_body(send.send)):
            continue
        rows = by_text[send.place_key, body]
        left = bisect_left(rows, send.at - ECHO_WINDOW, key=lambda row: row.at)
        right = bisect_right(rows, send.at + ECHO_WINDOW, key=lambda row: row.at)
        matches.extend((abs(echo.at - send.at), send, echo) for echo in rows[left:right])
    for _, send, echo in sorted(matches, key=lambda match: (match[0], match[1].order, match[2].order)):
        if not send.event and echo.evt_id not in paired:
            attach(send, echo)

    return sorted([*sends, *(row for row in events if row.evt_id not in paired)], key=lambda row: row.order)


class TimelineMixin:
    def _has_index(self, name: str) -> bool:
        cache = getattr(self, "_index_cache", None)
        if cache is None:
            cache = {}
            self._index_cache = cache
        if name not in cache:
            cache[name] = self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (name,)).fetchone() is not None
        return cache[name]

    def _event_query(self, places, since, before, *, dedup_keys=None, legacy_receipts=None,
                     assistant=None, ids=None):
        conditions = ["""json_extract(data,'$.kind') = 'message'
                         AND (coalesce(json_extract(data,'$.disposition'), 'accepted') = 'accepted'
                            OR (json_extract(data,'$.seen_from') = 'assistant'
                                AND json_extract(data,'$.from_self') = 1))
                         AND json_extract(data,'$.channel_id') IS NOT NULL
                         AND json_extract(data,'$.place.id') IS NOT NULL"""]
        params = []
        if assistant or dedup_keys is not None or legacy_receipts is not None:
            conditions.append(ASSISTANT_ECHO)
        elif assistant is False:
            conditions.append(f"NOT coalesce(({ASSISTANT_ECHO}), 0)")
        if ids is not None:
            conditions.append("id IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(sorted(ids)))
        if dedup_keys is not None:
            if not dedup_keys:
                return None, ()
            conditions.append("json_extract(data,'$.dedup_key') IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(sorted(dedup_keys)))
        if legacy_receipts is not None:
            conditions.append("""EXISTS (SELECT 1 FROM json_each(?) r
                WHERE substr(json_extract(data,'$.dedup_key'), -length(r.value)-1) = ':' || r.value)""")
            params.append(json.dumps(sorted(legacy_receipts)))
        if places is not None:
            channels = defaultdict(list)
            for place in places:
                channel, _, place_id = place.partition(":")
                channels[channel].append(place_id)
            filters = []
            for channel, place_ids in channels.items():
                if len(place_ids) == 1:
                    place_match, value = '= ?', place_ids[0]
                else:
                    place_match, value = 'IN (SELECT value FROM json_each(?))', json.dumps(place_ids)
                filters.append("(json_extract(data,'$.channel_id') = ? "
                               f"AND json_extract(data,'$.place.id') {place_match})")
                params.extend((channel, value))
            if not filters:
                return None, ()
            conditions.append("(" + " OR ".join(filters) + ")")
        for operator, bound in ((">=", since), ("<=", before)):
            if bound is not None:
                conditions.append(f"{EVENT_TIME} {operator} julianday(?)")
                params.append(bound.isoformat())
        # With both a place and exact receipts SQLite may otherwise choose the place history index.
        source = "events"
        if dedup_keys is not None and self._has_index("ix_events_dedup_key"):
            source += " INDEXED BY ix_events_dedup_key"
        return f"FROM {source} WHERE " + " AND ".join(conditions), params

    def _timeline_events(self, places, since=None, before=None, *, dedup_keys=None, legacy_receipts=None):
        clause, params = self._event_query(places, since, before, dedup_keys=dedup_keys,
                                           legacy_receipts=legacy_receipts)
        if clause is None:
            return []
        order = "" if dedup_keys is not None else f" ORDER BY {EVENT_TIME}, rowid"
        rows = self.db.execute(f"SELECT rowid, data {clause}{order}", params)
        accounts = self._person_directory()[0]
        items = []
        for order, data in rows:
            event = Event.model_validate_json(data)
            row = _event_item(event, order, accounts)
            items.append(row)
        attachments = TimelineAttachments(self, items)
        for row in items:
            row.labels = event_labels(self, row.event, attachments=attachments)
        return items

    def _pair_echoes(self, places, since=None, before=None, *, dedup_keys=None, legacy_receipts=None):
        clause, params = self._event_query(places, since, before, assistant=True, dedup_keys=dedup_keys,
                                           legacy_receipts=legacy_receipts)
        if clause is None:
            return
        rows = self.db.execute(f"""SELECT rowid, id, json_extract(data,'$.occurred_at'),
            json_extract(data,'$.channel_id') || ':' || json_extract(data,'$.place.id'),
            json_extract(data,'$.dedup_key'), json_extract(data,'$.bat_id'), json_extract(data,'$.content'),
            CASE WHEN json_extract(data,'$.enrich.transcript.status')='ok'
            THEN json_extract(data,'$.enrich.transcript.text') END {clause}""", params)
        for order, id, at, place, dedup, batch, parts, transcript in rows:
            body, text = pair_text(parts)
            event = _PairMessage(id, body, dedup_key=dedup, bat_id=batch)
            yield TimelineItem(datetime.fromisoformat(at), place, "assistant", "助手",
                               "\n".join(filter(None, (text, transcript))), event=event, event_order=order)

    def _context_events(self, places, since=None, before=None, *, assistant, ids=None,
                        dedup_keys=None, legacy_receipts=None, keys_only=False):
        clause, params = self._event_query(places, since, before, assistant=assistant, ids=ids,
            dedup_keys=dedup_keys, legacy_receipts=legacy_receipts)
        if clause is None:
            return
        order = "" if assistant else " ORDER BY stamp DESC, rowid DESC"
        fields = ("id, json_extract(data,'$.occurred_at'), json_extract(data,'$.channel_id'), "
                  "json_extract(data,'$.place.id')") if keys_only else _MESSAGE_JSON
        rows = self.db.execute(f"SELECT rowid, {EVENT_TIME} AS stamp, {fields} {clause}{order}", params)
        if keys_only:
            def project(row):
                rowid, _, event_id, at, channel, place = row
                return _MessageKey(event_id, f"{channel}:{place}", datetime.fromisoformat(at), rowid)
        else:
            accounts = self._person_directory()[0]

            def project(row):
                rowid, _, data = row
                return _event_item(_MessageEvent.model_validate_json(data), rowid, accounts)

        if assistant:
            yield from map(project, rows)
            return
        # SQLite rounds julianday to milliseconds. Keep the original datetime
        # and rowid ordering for messages within the same SQLite timestamp.
        for _, tied in groupby(rows, key=lambda row: row[1]):
            yield from sorted(map(project, tied), key=lambda item: item.order, reverse=True)

    def hydrate_context_page(self, page):
        ids = [row.evt_id for row in page if isinstance(row, _MessageKey)]
        if not ids:
            return page
        accounts = self._person_directory()[0]
        rows = self.db.execute(f"SELECT rowid, {_MESSAGE_JSON} FROM events "
            "WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(ids),))
        items = {}
        for rowid, data in rows:
            event = _MessageEvent.model_validate_json(data)
            items[event.id] = _event_item(event, rowid, accounts)
        return [items[row.evt_id] if isinstance(row, _MessageKey) else row for row in page]

    def _timeline_sends(self, *, places=None, since=None, before=None, statuses=("sent",),
                        from_node=None, owner_only=False, receipts=None, pair_keys=False):
        conditions = ["p.status IN (SELECT value FROM json_each(?))"]
        params = [json.dumps(statuses)]
        if receipts is not None:
            if not receipts:
                return []
            conditions.append("json_extract(s.data,'$.channel_message_id') IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(sorted(receipts)))
        if places is not None:
            conditions.append("p.place IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(sorted(places)))
        if from_node is not None:
            conditions.append("json_extract(s.data,'$.from_node') IN (?, 'core')")
            params.append(from_node)
        if owner_only:
            owner_places, owner_id = self._owner_destinations()
            conditions.append(OWNER_SEND)
            params.extend((owner_id, json.dumps(sorted(owner_places))))
        if receipts is not None:
            source = "sends s INDEXED BY ix_sends_channel_message_id CROSS JOIN send_index p"
        else:
            index = "ix_send_place_time" if places is not None else "ix_send_time"
            source = f"send_index p INDEXED BY {index} CROSS JOIN sends s"
        projection = ("s.id, json_extract(s.data,'$.channel_message_id'), json_extract(s.data,'$.content'), "
                      "json_extract(s.data,'$.from_node'), json_extract(s.data,'$.target.topic')") if pair_keys else "s.data"
        statement = f"""SELECT {projection}, p.place, p.at, p.topic
            FROM {source} WHERE p.snd_id=s.id AND {' AND '.join(conditions)}"""
        bounds = [(op, bound.isoformat()) for op, bound in ((">=", since), ("<=", before)) if bound is not None]
        if bounds:
            # Unknown times can still pair by receipt. Separate that index seek
            # so the range scan never has to walk all older sends.
            known = " AND ".join(f"julianday(p.at) {op} julianday(?)" for op, _ in bounds)
            statement += " AND " + known + " UNION ALL " + statement + " AND julianday(p.at) IS NULL"
            params = [*params, *(at for _, at in bounds), *params]
        rows = self.db.execute(statement, params).fetchall()
        if not rows:
            return []
        if pair_keys:
            asks, names = self._send_metadata([row[0] for row in rows])
            paired = []
            for id, receipt, parts, node, target_topic, place, at, topic in rows:
                body, text = pair_text(parts)
                sender = asks[id].from_node if id in asks and node == "core" else node
                name = names.get(sender) or ("核心" if sender == "core" else sender)
                paired.append(TimelineItem(datetime.fromisoformat(at) if at else None, place,
                    "assistant", name, text, send=_PairMessage(id, body, channel_message_id=receipt),
                    topic=target_topic or topic))
            return sorted(paired, key=lambda item: item.order)
        return self._timeline_send_items(((SendRequest.model_validate_json(data), place, sent_at, topic)
                                          for data, place, sent_at, topic in rows), from_node=from_node)

    def _send_metadata(self, send_ids):
        names = dict(self.db.execute("SELECT id,json_extract(data,'$.name') FROM nodes"))
        notices = {snd: key.removeprefix(ASK_NOTICE_PREFIX) for key, snd in self.db.execute("""
            SELECT key, json_extract(value,'$.snd_id') FROM meta WHERE key GLOB 'gate:ask_notice:*'
            AND json_extract(value,'$.snd_id') IN (SELECT value FROM json_each(?))""", (json.dumps(send_ids),))}
        for id in send_ids:
            if id.startswith("snd_notice_"):
                notices.setdefault(id, id.removeprefix("snd_notice_"))
        asks = self.asks.get_many(notices.values()) if notices else {}
        return {id: asks[ask] for id, ask in notices.items() if ask in asks}, names

    def _timeline_send_items(self, rows, *, from_node=None):
        rows = list(rows)
        asks, names = self._send_metadata([send.id for send, *_ in rows])
        items = []
        for send, place_key, sent_at, topic in rows:
            ask = asks.get(send.id)
            owner = ask.from_node if ask and send.from_node == "core" else send.from_node
            if from_node is not None and owner != from_node:
                continue
            name = names.get(owner) or ("核心" if owner == "core" else owner)
            labels = unique([*send.labels, *ask_labels(self, ask)]) if ask else send.labels
            items.append(TimelineItem(datetime.fromisoformat(sent_at) if sent_at else None,
                place_key, "assistant", name, text_parts(send.content), send=send, from_node_name=name,
                topic=getattr(send.target, "topic", None) or topic, source_refs=send.source_refs,
                labels=labels, ask_id=ask.id if ask else None, ask_code=ask.code if ask else None,
                owner_node=owner))
        return sorted(items, key=lambda row: row.order)

    def _owner_destinations(self):
        owner = self.owner_person()
        config = self.db.execute("SELECT data FROM config_versions ORDER BY version DESC LIMIT 1").fetchone()
        snapshot = json.loads(config[0]) if config else {}
        channels = snapshot.get("channels", {}).get("channels", [])
        assistant = {channel["id"] for channel in channels if channel["seen_from"] == "assistant"}
        places = {"console:owner", *snapshot.get("gate", {}).get("owner_private_places", [])}
        if owner:
            places.update(place.place_key for place in self.places.list(
                peer_person_id=owner.id, kind="direct", limit=None)
                if place.place_key.split(":", 1)[0] in assistant)
        return places, owner.id if owner else None

    def _timeline(self, places, since=None, before=None, *, events_for=None, pair_keys=False):
        # Load a margin to keep the counterpart of an echo at the edge of the window.
        events_for = self._timeline_events if events_for is None else events_for
        lower = since - ECHO_WINDOW if since else None
        upper = before + ECHO_WINDOW if before else None
        events = list(events_for(places, lower, upper))
        sends = self._timeline_sends(places=places, since=lower, before=upper, pair_keys=pair_keys)
        if lower or upper:
            # Exact receipts bind even when the echo clock falls outside the fuzzy window.
            echo_refs = {(row.place_key, key) for row in events if row.role == "assistant"
                         for key in reference_keys(row.event.dedup_key)}
            send_refs = {(row.place_key, row.send.channel_message_id) for row in sends
                         if row.send.channel_message_id}
            missing_sends, missing_echoes = echo_refs - send_refs, send_refs - echo_refs
            extra_sends = self._timeline_sends(places={place for place, _ in missing_sends},
                receipts={key for _, key in missing_sends}, pair_keys=pair_keys)
            extra_events = self._receipt_echoes(missing_echoes, sends, events_for=events_for)
            events = list({row.evt_id: row for row in [*events, *(row for row in extra_events
                if any((row.place_key, key) in send_refs for key in reference_keys(row.event.dedup_key)))]}.values())
            sends = sorted({row.snd_id: row for row in [*sends, *(row for row in extra_sends
                if (row.place_key, row.send.channel_message_id) in echo_refs)]}.values(), key=lambda row: row.order)
        return merge_echoes(events, sends)

    def _receipt_echoes(self, missing, sends, *, events_for=None):
        events_for = self._timeline_events if events_for is None else events_for
        places = {place for place, _ in missing if place}
        keys = {dedup for place, receipt in missing if place
                for dedup in (receipt, f"{place.split(':', 1)[0]}:{receipt}")}
        events = list(events_for(places, dedup_keys=keys))
        found = {(row.place_key, key) for row in events for key in reference_keys(row.event.dedup_key)}
        # Older adapters may have inserted extra components before the receipt.
        by_place = defaultdict(list)
        for row in sends:
            ref = (row.place_key, row.send.channel_message_id)
            if row.at and row.place_key and ref in missing and ref not in found:
                by_place[row.place_key].append(row)
        for place, rows in by_place.items():
            first, last = rows[0].at, rows[-1].at
            events.extend(events_for({place}, first - LEGACY_RECEIPT_WINDOW,
                last + LEGACY_RECEIPT_WINDOW, legacy_receipts={row.send.channel_message_id for row in rows}))
        return events

    def _install_page_functions(self):
        if getattr(self, "_page_connection", None) is self.db:
            return
        def exact(at):
            return datetime.fromisoformat(at).astimezone(timezone.utc).isoformat(timespec="microseconds")

        def match(query, content, transcript, channel, account, display, perspective, from_self):
            person = self._person_cache[0].get((channel, account))
            owner = channel == "console" or (person and person.is_owner) or (perspective == "owner" and from_self)
            display = (display or "").strip()
            name = "本人" if owner else (person.name if person else display if display != account else "") or "未登记的人"
            _, text = pair_text(content)
            return matches_query(query, text, transcript, name)

        self.db.create_function("timeline_instant", 1, exact, deterministic=True)
        self.db.create_function("timeline_matches", 8, match)
        self._page_connection = self.db

    def _select_page(self, places, since, before, limit, *, anchor=None, exclude=(), batch=None,
                     seen=(), ids=(), query="", after_anchor=False):
        if limit == 0 or places == set():
            return []
        anchor_row = self.db.execute("SELECT rowid FROM events WHERE id=?", (anchor.id,)).fetchone() if anchor else None
        excluded, seen = set(exclude), set(seen)
        if anchor:
            excluded.add(anchor.id)
        # julianday uses millisecond precision. A second key resolves ties using the
        # original timezone-aware timestamp before applying LIMIT.
        self._install_page_functions()
        clause, params = self._event_query(places, since, before, assistant=False, ids=ids or None)
        stamp = "timeline_instant(json_extract(data,'$.occurred_at'))"
        for bound, op in ((since, ">="), (before, "<")):
            if bound is None:
                continue
            comparison = f"{stamp} {op} ?"
            value = bound.astimezone(timezone.utc).isoformat(timespec="microseconds")
            if anchor and bound == anchor.occurred_at and (after_anchor == (op == ">=")):
                row_op = ">" if after_anchor else "<"
                comparison = f"({stamp} {row_op} ? OR ({stamp} = ? AND rowid {row_op} ?))"
                params.extend((value, value, anchor_row[0] if anchor_row else None))
            else:
                params.append(value)
            clause += " AND " + comparison
        if excluded or seen:
            clause += " AND id NOT IN (SELECT value FROM json_each(?))"
            params.append(json.dumps(sorted(excluded | seen)))
        if batch:
            clause += " AND json_extract(data,'$.bat_id') IS NOT ?"
            params.append(batch)
        accounts = self._person_directory()[0]
        if query:
            params.append(query)
            clause += """ AND timeline_matches(?,json_extract(data,'$.content'), CASE WHEN
                json_extract(data,'$.enrich.transcript.status')='ok' THEN json_extract(data,'$.enrich.transcript.text') END,
                json_extract(data,'$.channel_id'), json_extract(data,'$.sender.account'), json_extract(data,'$.sender.display_name'),
                json_extract(data,'$.seen_from'), json_extract(data,'$.from_self'))"""
        keys = self.db.execute(f"""SELECT id, rowid, json_extract(data,'$.occurred_at'),
            json_extract(data,'$.channel_id'), json_extract(data,'$.place.id') {clause}
            ORDER BY {EVENT_TIME} DESC, {stamp} DESC, rowid DESC LIMIT ?""", (*params, -1 if limit is None else limit))
        ordinary = [_MessageKey(id, f"{channel}:{place}", datetime.fromisoformat(at), order)
                    for id, order, at, channel, place in keys]
        # A receipt can bind an echo across the page boundary. Reconcile compact
        # pairing keys independently of the LIMIT on ordinary event IDs.
        special = self._timeline(places, since, before, events_for=self._pair_echoes, pair_keys=True)

        def eligible(row):
            if (row.evt_id in excluded or seen.intersection(row.keys) or ids and row.evt_id not in ids
                    or batch and row.event and row.event.bat_id == batch):
                return False
            if since and (row.at is None or row.at < since):
                return False
            if before and (row.at is None or row.at > before):
                return False
            if after_anchor and row.at == anchor.occurred_at:
                return bool(row.event and anchor_row and row.event_order > anchor_row[0])
            if before and row.at == before:
                return bool(anchor and before == anchor.occurred_at and row.event and anchor_row
                            and row.event_order < anchor_row[0])
            return matches_query(query, row.text, row.speaker, row.topic)

        paired = (row for row in reversed(special) if eligible(row))
        page = list(islice(merge(ordinary, paired, key=lambda row: row.order, reverse=True), limit))
        events = self.events.get_many(row.evt_id for row in page if row.evt_id)
        sent = self.sends.get_many(row.snd_id for row in page if row.send) if any(row.send for row in page) else {}
        sends = {item.snd_id: item for item in self._timeline_send_items(
            (sent[row.snd_id], row.place_key, row.at.isoformat() if row.at else None, row.topic)
            for row in page if row.send)} if sent else {}
        for i, row in enumerate(page):
            if isinstance(row, _MessageKey):
                page[i] = _event_item(events[row.evt_id], row.event_order, accounts)
            elif row.send:
                item = sends[row.snd_id]
                if row.event:
                    item.event, item.event_order = events[row.evt_id], row.event_order
                page[i] = item
            else:
                page[i] = _event_item(events[row.evt_id], row.event_order, accounts)
        attachments = TimelineAttachments(self, page)
        for row in page:
            if row.event:
                row.labels = unique([*row.labels, *event_labels(self, row.event, attachments=attachments)])
        return page

    def injection_pages(self, place, anchor, after, *, later=False, oldest=False, page_size=48,
                        exclude=(), seen=()):
        """Stream indexed timestamp ranges, keeping same-millisecond ties together.

        Page boundaries come from both raw sources. _select_page still reconciles
        fuzzy and exact receipts beyond each boundary before filtering by anchor.
        """
        direction = "ASC" if oldest else "DESC"
        lower, upper = (anchor.occurred_at, None) if later else (after, anchor.occurred_at)
        clause, params = self._event_query({place}, lower, upper)
        events = self.db.execute(f"""SELECT {EVENT_TIME}, json_extract(data,'$.occurred_at')
            {clause} ORDER BY {EVENT_TIME} {direction}, rowid {direction}""", params)
        stop = "AND julianday(at) <= julianday(?)" if upper else ""
        bounds = (lower.isoformat(), upper.isoformat()) if upper else (lower.isoformat(),)
        sends = self.db.execute(f"""SELECT julianday(at), at FROM send_index
            WHERE status='sent' AND place=? AND julianday(at) >= julianday(?) {stop}
            ORDER BY julianday(at) {direction}""",
            (place, *bounds))
        stamps = merge(events, sends, key=lambda row: row[0], reverse=not oldest)
        groups = groupby(stamps, key=lambda row: row[0])
        group = next(groups, None)
        while group:
            times = []
            while group and len(times) < page_size:
                times.extend(datetime.fromisoformat(at) for _, at in group[1])
                group = next(groups, None)
            start, end = max(lower, min(times)), max(times) + timedelta(microseconds=1)
            if upper:
                end = min(upper, end)
            if end < start:
                continue
            page = self._select_page({place}, start, end, len(times), anchor=anchor,
                                     exclude=exclude, seen=seen, after_anchor=later)
            if page:
                yield page[::-1], bool(group)

    def place_timeline_before(self, place_key, *, anchor=None, before_at=None, exclude_bat_id=None,
                              exclude_evt_ids=(), after_at=None, seen_keys=(), limit=20):
        before = before_at if before_at is not None else anchor.occurred_at if anchor else None
        return self._select_page({place_key}, after_at, before, limit, anchor=anchor,
            exclude=exclude_evt_ids, batch=exclude_bat_id, seen=seen_keys)[::-1]

    def place_timeline_after(self, place_key, *, anchor, exclude_evt_ids=(), limit=20):
        return self._select_page({place_key}, anchor.occurred_at, None, limit, anchor=anchor,
            exclude=exclude_evt_ids, after_anchor=True)[::-1]

    def _search_places(self, place_key, allowed_places, events):
        places = set(allowed_places) if allowed_places is not None else None
        if place_key is not None:
            places = {place_key} if places is None else places & {place_key}
        if events is not None:
            event_places = {event_place(event) for event in events} - {None}
            places = event_places if places is None else places & event_places
        return places

    def iter_context_timeline(self, *, place_key=None, allowed_places=None, evt_ids=(), since=None, before=None,
                              keys_only=False):
        ids = set(evt_ids)
        events = [event for id in ids if (event := self.events.get(id))] if ids else None
        places = self._search_places(place_key, allowed_places, events)
        if places == set():
            return
        # Ordinary messages cannot merge with sends. Reconcile echoes across the
        # complete scope before streaming ordinary history in descending order.
        special = ()
        if events is None or any(event.seen_from == 'assistant' and event.from_self for event in events):
            special = reversed(self._timeline(places, since, before,
                events_for=partial(self._context_events, assistant=True)))
        lower = since - ECHO_WINDOW if since else None
        upper = before + ECHO_WINDOW if before else None
        ordinary = self._context_events(places, lower, upper, assistant=False, ids=ids or None, keys_only=keys_only)
        for row in merge(ordinary, special, key=lambda item: item.order, reverse=True):
            if ((not ids or row.evt_id in ids)
                    and (since is None or row.at is not None and row.at >= since)
                    and (before is None or row.at is not None and row.at < before)):
                yield row

    def search_timeline(self, *, place_key=None, allowed_places=None, query="", evt_ids=(), since=None,
                        before=None, limit=20):
        ids = set(evt_ids)
        places = self._search_places(place_key, allowed_places, None)
        if ids:
            rows = self.db.execute("""SELECT json_extract(data,'$.channel_id') || ':' || json_extract(data,'$.place.id')
                FROM events WHERE id IN (SELECT value FROM json_each(?))""", (json.dumps(sorted(ids)),))
            found = {row[0] for row in rows if row[0]}
            places = found if places is None else places & found
        return self._select_page(places, since, before, limit, ids=ids, query=query)

    def iter_owner_notices(self, since, exclude_place):
        owner_places, owner_id = self._owner_destinations()
        cursor = self.db.execute(f"""SELECT s.data, p.place, p.at, p.topic FROM send_index p
            INDEXED BY ix_send_time CROSS JOIN sends s
            WHERE p.status='sent' AND julianday(p.at) >= julianday(?) AND p.place <> ? AND p.snd_id=s.id
              AND {OWNER_SEND}
            ORDER BY julianday(p.at) DESC""",
            (since.isoformat(), exclude_place, owner_id, json.dumps(sorted(owner_places))))
        while rows := cursor.fetchmany(32):
            items = self._timeline_send_items((SendRequest.model_validate_json(data), place, at, topic)
                                              for data, place, at, topic in rows)
            yield from (item for item in reversed(items) if item.at >= since)

    def recent_owner_sends(self, *, from_node=None, topic=None, query="", since=None,
                           statuses=("sent", "deferred", "dry_run"), limit=20):
        return [row for row in reversed(self._timeline_sends(
                    since=since, statuses=statuses, from_node=from_node, owner_only=True))
                if (since is None or row.at is not None and row.at >= since)
                and (topic is None or row.topic == topic)
                and matches_query(query, row.text, row.speaker, row.topic)][:limit]

    def _exact_reply_event(self, event, place):
        ref = event.reply_to
        target = self.events.get(ref)
        if not target:
            for dedup_key in (ref, f"{event.channel_id}:{ref}"):
                candidates = self.events.list(dedup_key=dedup_key, limit=1)
                if candidates and event_place(candidates[0]) == place:
                    target = candidates[0]
                    break
        if target and target.id != event.id and event_place(target) == place:
            return target
        return None

    def _reply_receipts(self, event):
        receipts = {*reference_keys(event.reply_to), f"{event.channel_id}:{event.reply_to}"}
        receipts.discard("")
        return receipts

    def _short_reply_event(self, event):
        # Legacy adapter keys can have arbitrary components before the receipt.
        at = event.occurred_at
        suffix_sql, suffix_params = _receipt_suffix(EVENT_RECEIPT, EVENT_RECEIPT_TAIL, event.reply_to)
        row = self.db.execute(f"""SELECT data FROM events WHERE
            json_extract(data,'$.channel_id') = ? AND json_extract(data,'$.place.id') = ?
            AND {EVENT_TIME} BETWEEN julianday(?) AND julianday(?)
            AND id <> ? AND json_extract(data,'$.kind') = 'message'
            AND (coalesce(json_extract(data,'$.disposition'), 'accepted') = 'accepted'
                 OR (json_extract(data,'$.seen_from') = 'assistant' AND json_extract(data,'$.from_self') = 1))
            AND {suffix_sql}
            ORDER BY {EVENT_TIME} DESC, rowid DESC LIMIT 1""",
            (event.channel_id, event.place.id, (at - REPLY_LOOKBACK - ECHO_WINDOW).isoformat(),
             (at + ECHO_WINDOW).isoformat(), event.id, *suffix_params)).fetchone()
        return Event.model_validate_json(row[0]) if row else None

    def _legacy_reply_send_time(self, event, place):
        at = event.occurred_at
        # Use an indexed tail before checking the full legacy suffix.
        suffix_sql, suffix_params = _receipt_suffix(SEND_RECEIPT, SEND_RECEIPT_TAIL, event.reply_to)
        return self.db.execute(f"""SELECT {SEND_TIME} AS sent_at
            FROM sends s LEFT JOIN meta route ON route.key = 'send_route:' || s.id
            LEFT JOIN meta topic ON topic.key = 'outbound_topic:' || s.id
            WHERE {SEND_WITH_RECEIPT} AND {suffix_sql} AND {SEND_PLACE} = ?
            AND (sent_at IS NULL OR julianday(sent_at) BETWEEN julianday(?) AND julianday(?))
            ORDER BY julianday(sent_at) DESC LIMIT 1""",
            (*suffix_params, place, (at - REPLY_LOOKBACK - ECHO_WINDOW).isoformat(),
             (at + ECHO_WINDOW).isoformat())).fetchone()

    def _redeliver_receipt_matches(self, place, *, exact_receipts=None, legacy_ref=None,
                                  reply_at=None) -> list[tuple[SendRequest, dict]]:
        if exact_receipts is not None and not exact_receipts:
            return []
        rows = self.db.execute("""SELECT value FROM meta WHERE key GLOB 'redeliver_receipt:*'
            AND json_extract(value, '$.place_key') = ?""", (place,))
        matches = []
        for raw, in rows:
            info = json.loads(raw)
            receipt = info["channel_message_id"]
            if exact_receipts is not None and receipt not in exact_receipts:
                continue
            if legacy_ref is not None and not (message_id_matches(legacy_ref, receipt)
                                               or message_id_matches(receipt, legacy_ref)):
                continue
            if reply_at is not None:
                at = datetime.fromisoformat(info["at"])
                if not reply_at - REPLY_LOOKBACK - ECHO_WINDOW <= at <= reply_at + ECHO_WINDOW:
                    continue
            if (orig := self.sends.get(info["snd_id"])) is not None:
                matches.append((orig, info))
        return matches

    def _redeliver_reply_item(self, place, ref, matches):
        orig, info = max(matches, key=lambda match: (match[1]["channel_message_id"] == ref,
            len(match[1]["channel_message_id"]), datetime.fromisoformat(match[1]["at"]), match[0].id))
        receipt = info["channel_message_id"]
        send = orig.model_copy(update={"channel_message_id": receipt})
        items = self._timeline_send_items([(send, place, info["at"], info["topic"])])
        echoes = self._receipt_echoes({(place, receipt)}, items)
        merge_echoes(echoes, items)
        return items[0]

    def reply_targets_assistant(self, event):
        """Identify the reply direction without building a conversation timeline."""
        place = event_place(event)
        if not place or not event.reply_to:
            return False
        target = self._exact_reply_event(event, place)
        if target:
            return target.kind == "message" and target.seen_from == "assistant" and bool(target.from_self)
        if _bare_qq_reference(event):
            return False
        receipts = self._reply_receipts(event)
        if self.db.execute(f"""SELECT 1 FROM sends s INDEXED BY ix_sends_channel_message_id
                LEFT JOIN meta route ON route.key = 'send_route:' || s.id
                LEFT JOIN meta topic ON topic.key = 'outbound_topic:' || s.id
                WHERE {SEND_WITH_RECEIPT} AND {SEND_RECEIPT} IN (SELECT value FROM json_each(?))
                AND {SEND_PLACE} = ? LIMIT 1""",
                (json.dumps(sorted(receipts)), place)).fetchone():
            return True
        if self._redeliver_receipt_matches(place, exact_receipts=receipts):
            return True
        target = self._short_reply_event(event)
        send_time = self._legacy_reply_send_time(event, place)
        if send_time and (not target or send_time[0] and datetime.fromisoformat(send_time[0]) > target.occurred_at):
            return True
        redeliveries = self._redeliver_receipt_matches(place, legacy_ref=event.reply_to, reply_at=event.occurred_at)
        if any(not target or datetime.fromisoformat(info["at"]) > target.occurred_at for _, info in redeliveries):
            return True
        return bool(target and target.seen_from == "assistant" and target.from_self)

    def resolve_reply_target(self, event):
        place = event_place(event)
        ref = event.reply_to
        if not place or not ref:
            return None
        target = self._exact_reply_event(event, place)
        if target:
            if target.kind == "message" and target.seen_from == "assistant" and target.from_self:
                matches = self._redeliver_receipt_matches(place, exact_receipts=reference_keys(target.dedup_key))
                if matches:
                    return self._redeliver_reply_item(place, ref, matches)
            at = target.occurred_at
            return next((row for row in self._timeline({place}, at, at)
                         if row.evt_id == target.id), None)

        if _bare_qq_reference(event):
            return None
        receipts = self._reply_receipts(event)
        sends = self._timeline_sends(places={place}, receipts=receipts)
        if sends:
            send = max(sends, key=lambda row: (row.send.channel_message_id == ref,
                                              len(row.send.channel_message_id), row.order))
            if send.at:
                return next((row for row in self._timeline({place}, send.at, send.at)
                             if row.snd_id == send.snd_id), send)
            echoes = self._receipt_echoes({(place, send.send.channel_message_id)}, [send])
            merge_echoes(echoes, [send])
            return send

        matches = self._redeliver_receipt_matches(place, exact_receipts=receipts)
        if matches:
            return self._redeliver_reply_item(place, ref, matches)

        target = self._short_reply_event(event)
        send_time = self._legacy_reply_send_time(event, place)
        normal_send_at = datetime.fromisoformat(send_time[0]) if send_time and send_time[0] else None
        matches = self._redeliver_receipt_matches(place, legacy_ref=ref, reply_at=event.occurred_at)
        if matches:
            item = self._redeliver_reply_item(place, ref, matches)
            if ((not target or item.evt_id == target.id or item.at > target.occurred_at)
                    and (normal_send_at is None or item.at >= normal_send_at)):
                return item
        if not send_time:
            if target:
                at = target.occurred_at
                return next((row for row in self._timeline({place}, at, at) if row.evt_id == target.id), None)
            return None
        # Historical sends with nested receipts can merge with an echo at a different
        # timestamp. Only hydrate this compatibility window when such a receipt exists.
        for row in reversed(self._timeline({place}, event.occurred_at - REPLY_LOOKBACK, event.occurred_at)):
            if row.evt_id == event.id:
                continue
            mid = row.send.channel_message_id if row.send else None
            if (row.event and message_id_matches(row.event.dedup_key, ref)
                    or message_id_matches(ref, mid) or mid and message_id_matches(mid, ref)):
                return row
        return None

    def context_watermark(self, session_ref, place_key):
        key = f"ctx_wm:{session_ref}:{place_key}"
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if row:
            data = json.loads(row[0])
            return ContextWatermark(datetime.fromisoformat(data["at"]) if data["at"] else None,
                                    tuple(data["keys"]))
        return None

    def advance_context_watermark(self, session_ref, place_key, at, keys, *, replace=False):
        previous = self.context_watermark(session_ref, place_key) or ContextWatermark()
        latest = max((value for value in (at, previous.at) if value is not None), default=None)
        if replace:
            recent = list(dict.fromkeys(keys))[-256:]
        else:
            recent = list(reversed(list(dict.fromkeys(reversed([*previous.keys, *keys])))[:256]))
        self.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
            (f"ctx_wm:{session_ref}:{place_key}", json.dumps(
                {"at": latest.isoformat() if latest else None, "keys": recent})))
