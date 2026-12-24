"""Match group conversations across configured assistant and owner views."""
from collections import defaultdict
from dataclasses import replace
from datetime import timedelta
import json
import logging
import re
import unicodedata

from pydantic import ValidationError

from hypo_agent.schema import Event, OWNER_ALREADY_REPLIED, PlaceCard
from hypo_agent.shared.events import text_of
from hypo_agent.shared.paired_places import (
    PRIVATE_NAME, opaque_place_title, paired_assistant_place, paired_channel, paired_owner_place, paired_place_key,
)
from hypo_agent.store.labels import has_never_labels
from hypo_agent.store.timeline import event_place, message_id_matches, reference_keys


log = logging.getLogger(__name__)
MENTION_WINDOW = timedelta(seconds=45)
PAIRED_POLICY_FIELDS = ("speak_policy", "allow_assistant_speak", "chime_in", "attention", "watch_topics", "profile")
ADAPTER_SUFFIX = re.compile(r"(?:^|\n)[ \t]*\[(?:引用(?:回复)?:|(?:qq )?附件|[^\n]*,可按消息编号补查\])")
MENTION_PREFIX = re.compile(r"<@!?[^\s>]+>|(?<![\w.+-])@[\w-]+")
EMAIL = re.compile(r'(?:"(?:[^"\\]|\\.)+"|[A-Za-z0-9._%+-]+)@(?:[A-Za-z0-9.-]+\.[A-Za-z]{2,}|\[[^\]\s]+\])')


def normalize_mention_text(text: str, assistant_name: str | list[str] = "") -> str:
    body = unicodedata.normalize("NFKC", text).casefold()
    body = ADAPTER_SUFFIX.split(body, maxsplit=1)[0].strip()
    token_prefix = "emailtoken"
    while token_prefix in body:
        token_prefix += "x"
    emails = []

    def protect(match):
        token = f"{token_prefix}{len(emails)}token"
        emails.append((token, match.group()))
        return token

    body = EMAIL.sub(protect, body)
    names = [assistant_name] if isinstance(assistant_name, str) else assistant_name
    aliases = [re.escape(unicodedata.normalize("NFKC", name).casefold())
               for name in sorted(names, key=len, reverse=True) if name.strip()]
    if aliases:
        alias = "(?:" + "|".join(aliases) + ")"
        body = re.sub(rf"(?<![\w.+-])@{alias}(?![\w-])|^{alias}(?=[,:])", " ", body)
    body = " ".join(MENTION_PREFIX.sub(" ", body).strip(" ,:").split())
    for token, email in emails:
        body = body.replace(token, email)
    return body if len(body) >= 2 else ""


def save_paired_places(store, assistant_place_key: str, owner_place_key: str):
    with store.transaction():
        pairs = ((assistant_place_key, owner_place_key), (owner_place_key, assistant_place_key))
        # A match must not move an existing group's authorization onto another group.
        for place_key, counterpart in pairs:
            previous = paired_place_key(store, place_key)
            if previous and previous != counterpart:
                return
        for place_key, counterpart in pairs:
            store.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
                             (f"paired_place:{place_key}", json.dumps(counterpart)))
        assistant = store.places.get(assistant_place_key)
        owner = store.places.get(owner_place_key)
        if assistant is None:
            return
        original = assistant.model_copy()
        if (owner and opaque_place_title(assistant.title, assistant_place_key)
                and not opaque_place_title(owner.title, owner_place_key)):
            assistant.title = owner.title
        if assistant.speak_policy is None and assistant.allow_assistant_speak is None:
            row = store.db.execute("SELECT value FROM meta WHERE key=?",
                                   (f"paired_assistant_policy:{owner_place_key}",)).fetchone()
            if row:
                try:
                    policy = json.loads(row[0])
                    if isinstance(policy, dict):
                        updates = {key: policy[key] for key in PAIRED_POLICY_FIELDS if key in policy}
                        assistant = PlaceCard.model_validate({**assistant.model_dump(), **updates})
                except (json.JSONDecodeError, ValidationError):
                    log.warning("忽略无效的 同群助手策略")
        if assistant != original:
            store.places.put(assistant)


def _group_message(ctx, event):
    return (event.kind == "message" and event.place and event.place.kind == "group"
            and event.seen_from in ("assistant", "owner")
            and (channel := paired_channel(ctx, event.channel_id, event.seen_from, place=event_place(event)))
            and channel.id == event.channel_id
            and event.disposition != "ignored" and not event.passive_system
            and not (event.seen_from == "assistant" and event.from_self))


def find_counterpart_mention_event(ctx, event, *, window_s=45.0):
    if not event.addressed_to_assistant or not _group_message(ctx, event):
        return None
    assistant = paired_channel(ctx, event.channel_id, "assistant", place=event_place(event))
    name = [*assistant.assistant_aliases, assistant.title] if assistant else []
    body = normalize_mention_text(text_of((event,)), name)
    target = "owner" if event.seen_from == "assistant" else "assistant"
    channel = paired_channel(ctx, event.channel_id, target, place=event_place(event))
    if not body or _placeholder(body) or not channel:
        return None
    at = event.occurred_at
    window = timedelta(seconds=window_s)
    rows = ctx.store.db.execute("""
        SELECT data FROM events
        WHERE json_extract(data,'$.kind')='message'
          AND json_extract(data,'$.seen_from')=?
          AND json_extract(data,'$.channel_id')=?
          AND json_extract(data,'$.place.kind')='group'
          AND (json_extract(data,'$.mentions_assistant')=1
               OR json_extract(data,'$.enrich.mentions_assistant')=1)
          AND julianday(json_extract(data,'$.occurred_at')) BETWEEN julianday(?) AND julianday(?)
        ORDER BY rowid DESC
    """, (target, channel.id, (at - window).isoformat(), (at + window).isoformat()))
    place = event_place(event)
    existing = paired_place_key(ctx.store, place)
    candidates = defaultdict(list)
    for (data,) in rows:
        candidate = Event.model_validate_json(data)
        candidate_place = event_place(candidate)
        if (_group_message(ctx, candidate) and (existing is None or candidate_place == existing)
                and abs(candidate.occurred_at - at) <= window
                and normalize_mention_text(text_of((candidate,)), name) == body
                and compatible_senders(ctx, event, candidate)
                and not ctx.is_owner_place(candidate_place if target == "owner" else place)
                and paired_place_key(ctx.store, candidate_place) in (None, place)):
            candidates[candidate_place].append(candidate)
    if len(candidates) == 1:
        return min(next(iter(candidates.values())), key=lambda candidate: abs(candidate.occurred_at - at))
    return None


def find_counterpart_group_event(ctx, event, *, window_s=45.0, match_mention=True, require_verified_sender=True):
    if match_mention and require_verified_sender and event.addressed_to_assistant:
        return find_counterpart_mention_event(ctx, event, window_s=window_s)
    if not _group_message(ctx, event):
        return None
    place = event_place(event)
    paired = paired_owner_place(ctx, place) if event.seen_from == "assistant" else paired_assistant_place(ctx, place)
    assistant = paired_channel(ctx, event.channel_id, "assistant", place=event_place(event))
    name = [*assistant.assistant_aliases, assistant.title] if assistant else []
    body = normalize_mention_text(text_of((event,)), name)
    if not paired or not body or _placeholder(body):
        return None
    paired_channel_id, _, paired_id = paired.partition(":")
    target = "owner" if event.seen_from == "assistant" else "assistant"
    at = event.occurred_at
    window = timedelta(seconds=window_s)
    rows = ctx.store.db.execute("""
        SELECT data FROM events
        WHERE json_extract(data,'$.kind')='message'
          AND json_extract(data,'$.channel_id')=?
          AND json_extract(data,'$.place.id')=?
          AND json_extract(data,'$.seen_from')=?
          AND json_extract(data,'$.place.kind')='group'
          AND julianday(json_extract(data,'$.occurred_at')) BETWEEN julianday(?) AND julianday(?)
        ORDER BY abs(julianday(json_extract(data,'$.occurred_at')) - julianday(?)), rowid DESC
    """, (paired_channel_id, paired_id, target, (at - window).isoformat(), (at + window).isoformat(), at.isoformat()))
    matches = []
    for (data,) in rows:
        candidate = Event.model_validate_json(data)
        if (_group_message(ctx, candidate) and abs(candidate.occurred_at - at) <= window
                and normalize_mention_text(text_of((candidate,)), name) == body
                and compatible_senders(ctx, event, candidate, require_verified=require_verified_sender)):
            matches.append(candidate)
            if len(matches) > 1:
                return None
    return matches[0] if matches else None


def auto_bind_paired_account(ctx, assistant_event, owner_event, cp_person):
    """Only return an independently verified mapping. Message matches never verify accounts."""
    if not cp_person or cp_person.is_owner or not cp_person.confirmed_by_owner:
        return None
    if not assistant_event or not owner_event or not compatible_senders(ctx, assistant_event, owner_event):
        return None
    person = ctx.store.person_by_account(assistant_event.channel_id, assistant_event.sender.account)
    return person if person and person.id == cp_person.id else None


def try_pair_group_event(ctx, event):
    if not _group_message(ctx, event) or paired_place_key(ctx.store, event_place(event)):
        return
    counterpart = find_counterpart_mention_event(ctx, event)
    if counterpart:
        assistant, owner = (event, counterpart) if event.seen_from == "assistant" else (counterpart, event)
        save_paired_places(ctx.store, event_place(assistant), event_place(owner))


def compatible_senders(ctx, left, right, *, require_verified=True):
    if not left.sender or not right.sender:
        return False
    def person(event):
        if event.seen_from == "owner" and event.from_self:
            return ctx.store.owner_person()
        return ctx.store.person_by_account(event.channel_id, event.sender.account)

    first, second = person(left), person(right)
    if first and second and first.id != second.id:
        return False
    if left.reply_to and right.reply_to:
        if not set(reference_keys(left.reply_to)).intersection(reference_keys(right.reply_to)):
            return False
    if not require_verified:
        return True
    # Callers use the match for both authorization and immediate speaker attribution.
    # QQ OpenIDs and reader UIDs belong to different namespaces, even for namesakes.
    if first and second:
        return first.is_owner or first.confirmed_by_owner
    # Prefer same platform + same group kind + matching native sender account; keep @chatroom fallback for legacy data.
    same_group = (
        left.place and right.place and left.place.kind == right.place.kind == "group"
        and left.place.id == right.place.id
    )
    if same_group and left.sender.account and left.sender.account == right.sender.account:
        left_ch = next((c for c in ctx.config.current.channels.channels if c.id == left.channel_id), None)
        right_ch = next((c for c in ctx.config.current.channels.channels if c.id == right.channel_id), None)
        if left_ch and right_ch and left_ch.platform and left_ch.platform == right_ch.platform:
            return True
        if left.place.id.endswith("@chatroom"):
            return True
    return False


def _history_text(row):
    return "\n".join(part.text for part in row.event.content if part.type == "text" and part.text) if row.event else row.text


def _placeholder(body):
    return body.startswith("[") and body.endswith("]")


def merge_paired_history(ctx, events, history, owner_rows, *, assistant_place, enforce_labels, reference_rows=None):
    owner_place = paired_owner_place(ctx, assistant_place)
    if not owner_place:
        return history
    assistant = paired_channel(ctx, assistant_place.partition(":")[0], "assistant", place=assistant_place)
    if assistant is None:
        return history
    name = [*assistant.assistant_aliases, assistant.title]
    matches = defaultdict(dict)
    reference = history if reference_rows is None else reference_rows
    for row in reference:
        body = normalize_mention_text(_history_text(row), name)
        if row.event and row.role != "assistant" and not row.send and row.at and body and not _placeholder(body):
            matches[body][row.evt_id] = (row.event, row.at)
    for event in events:
        body = normalize_mention_text(text_of((event,)), name)
        if event_place(event) == assistant_place and not event.from_self and body and not _placeholder(body):
            matches[body][event.id] = (event, event.occurred_at)

    pairs, owner_counts = [], defaultdict(int)
    for row in owner_rows:
        if (row.place_key != owner_place or row.role == "assistant" or row.send is not None
                or (row.event and row.event.sender and row.event.sender.account == assistant.self_account)
                or (enforce_labels and has_never_labels(ctx.store, row.labels))):
            continue
        body = normalize_mention_text(_history_text(row), name)
        candidates = [event_id for event_id, (event, at) in matches.get(body, {}).items()
                      if row.event and row.at and abs(row.at - at) <= MENTION_WINDOW
                      and compatible_senders(ctx, event, row.event)]
        for event_id in candidates:
            owner_counts[event_id] += 1
        pairs.append((row, candidates))

    originals = {row.evt_id: row for row in history if row.evt_id}
    merged, added = {}, []
    for row, candidates in pairs:
        if len(candidates) != 1 or owner_counts[candidates[0]] != 1:
            added.append(row)
            continue
        event_id = candidates[0]
        original = originals.get(event_id)
        if original is None:
            # Keep a sidecar when a current anchor or watermark already covers the
            # text, but the other view has a newly visible attachment.
            if row.event and any(part.file_id for part in row.event.content):
                added.append(replace(row, source_refs=[event_id]))
            continue
        owner = original.role == "owner" or row.role == "owner"
        merged[event_id] = replace(original, role="owner" if owner else original.role,
            speaker="本人" if owner else original.speaker, mirror_event=row.event,
            source_refs=list(dict.fromkeys([*original.source_refs, row.evt_id])),
            labels=list({label.model_dump_json(): label for label in [*original.labels, *row.labels]}.values()))
    return sorted([*(merged.get(row.evt_id, row) for row in history), *added], key=lambda row: row.order)


def same_conversation(ctx, place, other):
    return bool(place and other and (place == other or other in (
        paired_owner_place(ctx, place), paired_assistant_place(ctx, place))))


def _later_messages(ctx, question, places):
    conditions, values = [], []
    for place in places:
        channel, _, place_id = place.partition(":")
        conditions.append("(json_extract(data,'$.channel_id')=? AND json_extract(data,'$.place.id')=?)")
        values.extend((channel, place_id))
    at = question.occurred_at.isoformat()
    rows = ctx.store.db.execute(f"""SELECT data FROM events WHERE ({' OR '.join(conditions)})
        AND json_extract(data,'$.kind')='message'
        AND coalesce(json_extract(data,'$.disposition'),'accepted') != 'ignored'
        AND NOT coalesce(json_extract(data,'$.passive_system'),0)
        AND NOT (coalesce(json_extract(data,'$.seen_from'),'')='assistant'
                 AND coalesce(json_extract(data,'$.from_self'),0)=1)
        AND (julianday(json_extract(data,'$.occurred_at')) > julianday(?)
             OR (julianday(json_extract(data,'$.occurred_at')) = julianday(?)
                 AND rowid > (SELECT rowid FROM events WHERE id=?)))
        ORDER BY julianday(json_extract(data,'$.occurred_at')), rowid""", (*values, at, at, question.id))
    return (Event.model_validate_json(row[0]) for row in rows)


def _quotes(reply, question, *, paired=False, same_platform=False):
    same_view = event_place(reply) == event_place(question)
    same_group_id = (
        paired and reply.place and question.place and reply.place.id == question.place.id
        and (same_platform or reply.place.id.endswith("@chatroom"))
    )
    return bool(reply.reply_to and (reply.reply_to == question.id or (
        (same_view or same_group_id) and message_id_matches(question.dedup_key, reply.reply_to))))


def _same_speaker(ctx, left, right):
    if not left.sender or not right.sender:
        return False
    if left.sender.account == right.sender.account:
        return True
    person = ctx.store.person_by_account(left.channel_id, left.sender.account)
    other = ctx.store.person_by_account(right.channel_id, right.sender.account)
    return bool(person and other and person.id == other.id)


def _group_answer(question, reply):
    # 未引用的群消息需要与问题有共同词片段，或是对点名的简短确认。
    prompt = normalize_mention_text(text_of((question,)))
    answer = text_of((reply,)).strip().casefold().rstrip("。！!，,~～")
    if question.mentions_owner and answer in {"好", "好的", "收到", "可以", "不行", "是", "不是", "嗯"}:
        return True
    if len(answer) == 1:
        return question.mentions_owner and answer in {"在", "行", "有", "没", "对"} and answer in prompt
    if "几点" in prompt and re.fullmatch(r"(?:上午|下午|晚上)?[一二三四五六七八九十两0-9]+点半?", answer):
        return True
    return any(pair.isalnum() and pair in prompt and pair not in {"不是", "这个", "那个", "我的", "你的"}
               for pair in (answer[i:i + 2] for i in range(len(answer) - 1)))


def first_owner_reply(ctx, question_id, any_reply, related_ids=()):
    question = ctx.store.events.get(question_id)
    if question is None or not question.place:
        return None
    place = event_place(question)
    paired = paired_owner_place(ctx, place) or paired_assistant_place(ctx, place)
    mirror = find_counterpart_group_event(ctx, question, match_mention=False) if paired else None
    questions = [question, *([mirror] if mirror and event_place(mirror) == paired else [])]
    quote_required = any(q.addressed_to_assistant or (q.place.kind == "direct" and q.seen_from == "assistant")
                         for q in questions)
    other_questions = {event.id for event in questions} | set(related_ids)
    implicit = None
    unambiguous = True
    channels_by_id = {c.id: c for c in ctx.config.current.channels.channels}

    def _same_platform(left, right):
        lc, rc = channels_by_id.get(left.channel_id), channels_by_id.get(right.channel_id)
        return bool(lc and rc and lc.platform and lc.platform == rc.platform)

    for event in _later_messages(ctx, question, [place, paired] if paired else [place]):
        if event.id in other_questions:
            continue
        if not _owner_message(ctx, event):
            if question.place.kind == "group" and (event.reply_to or event.mentions_owner
                    or any(mark in text_of((event,)) for mark in ("?", "？"))):
                unambiguous = unambiguous and any(
                    _same_speaker(ctx, event, q) and _quotes(event, q, paired=bool(paired), same_platform=_same_platform(event, q))
                    for q in questions
                )
            continue
        if not any_reply and not any(c.type == "text" and _written_text(c.text) for c in event.content):
            continue
        if event.reply_to:
            if any(_quotes(event, q, paired=bool(paired), same_platform=_same_platform(event, q)) for q in questions):
                return event
        elif (not quote_required and unambiguous and implicit is None
              and (question.place.kind != "group" or (
                  not _addresses_assistant(ctx, event, paired) and any(_group_answer(q, event) for q in questions)))):
            implicit = event
    return implicit


def _addresses_assistant(ctx, event, paired):
    if event.addressed_to_assistant:
        return True
    mirror = find_counterpart_group_event(ctx, event, match_mention=False) if paired else None
    return bool(mirror and mirror.addressed_to_assistant)


def _owner_message(ctx, event):
    if event.seen_from == "assistant" and event.from_self:
        return False
    if event.channel_id == "console" or (event.seen_from == "owner" and event.from_self):
        return True
    person = ctx.store.person_by_account(event.channel_id, event.sender.account) if event.sender else None
    return bool(person and person.is_owner)


def owner_reply_for_delivery(ctx, delivery, source_refs=()):
    """Resolve the messages a send addresses, following the original delivery for handoffs."""
    visited = set()
    while delivery and delivery.id not in visited:
        visited.add(delivery.id)
        questions = [event for event in delivery.events if event.kind == "message" and event.place
                     and not event.passive_system
                     and event.sender and not _owner_message(ctx, event) and not event.from_self]
        if questions:
            explicit = [event for event in questions if event.id in source_refs]
            latest = questions[-1]
            if not explicit and any(event_place(event) != event_place(latest)
                                    or not _same_speaker(ctx, event, latest) for event in questions[:-1]):
                return None
            replies = [first_owner_reply(ctx, event.id, False) for event in explicit or [latest]]
            return replies[0] if all(replies) else None
        if any(event.kind == "message" for event in delivery.events):
            return None
        delivery = ctx.store.deliveries.get(delivery.origin_dlv_id) if delivery.origin_dlv_id else None
    return None


def log_owner_already_replied(ctx, trace_id, reply, *, snd_id=None, dlv_id=None):
    log.info("%s trace_id=%s reply_evt_id=%s", OWNER_ALREADY_REPLIED, trace_id, reply.id)
    ctx.log(trace_id, "E4", "gate", "本人已回复，取消过时的发送", outcome="skipped",
            detail={"reason": OWNER_ALREADY_REPLIED, "reply_evt_id": reply.id},
            refs={"snd_id": snd_id, "dlv_id": dlv_id})


def _written_text(text):
    value = (text or "").strip()
    # 微信适配器将表情、图片等非文字内容保留成方括号占位；纯 Unicode 表情也没有字母数字。
    return not (value.startswith("[") and value.endswith("]")) and any(c.isalnum() for c in value)
