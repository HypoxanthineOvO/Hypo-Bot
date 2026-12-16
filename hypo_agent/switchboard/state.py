"""总机阶段提交与小型恢复数据。"""
from hypo_agent.realtime import MERGED, merged_event_ids, sender_key, superseded
from hypo_agent.store.timeline import event_place
from hypo_agent.shared.events import text_of
from hypo_agent.shared.meta import load, save
from hypo_agent.shared.provenance import _direct_identify
from hypo_agent.schema import AgentError, Matter, PersonTag, Route, Tags


def complete(ctx, batch, stage, summary=None, *, action="lookup", outcome="ok", detail=None):
    if superseded(ctx, batch.id):
        return
    batch.stage = stage
    batch.status = "closed"
    entry = ctx.entry(batch.id, stage, action, summary, outcome=outcome, detail=detail,
                      config_version=batch.config_version) if summary is not None else None
    ctx.store.batches.put(batch, entry)


def is_inbound_assistant_direct(event):
    return bool(event and event.kind == "message" and event.seen_from == "assistant" and not event.from_self
                and event.place and event.place.kind == "direct")


def identify(ctx, event, *, fast=False):
    from hypo_agent.inbox.paired_places import auto_bind_paired_account, find_counterpart_group_event, save_paired_places
    from hypo_agent.store.timeline import event_place

    person, owner, to_assistant = _direct_identify(ctx, event, fast=fast)
    if (not owner and event.kind == "message" and event.seen_from == "assistant"
            and event.place and event.place.kind == "group" and not event.from_self
            and (event.addressed_to_assistant or person is None)):
        counterpart = find_counterpart_group_event(ctx, event)
        if counterpart is not None:
            cp_person, cp_owner, _ = _direct_identify(ctx, counterpart, fast=fast)
            if cp_owner or (cp_person and cp_person.confirmed_by_owner):
                # Scheduler probes need the same owner classification. Persist pairing
                # and account binding during normal message processing.
                if not fast and event.addressed_to_assistant:
                    save_paired_places(ctx.store, event_place(event), event_place(counterpart))
                person, owner = cp_person, cp_owner
                if not fast and not cp_owner and not cp_person.is_owner:
                    person = auto_bind_paired_account(ctx, event, counterpart, cp_person) or cp_person
    return person, owner, to_assistant


def empty_tags():
    return Tags(person=PersonTag(known=False, level=0), from_owner=False, to_assistant=False,
        matter=Matter(category="unknown", about_owner=0, needs_action=0, urgent=0),
        owner_node=[], route=Route(action="hold", reason="等待分流"))


def initial_tags(ctx, event):
    person, owner, to_assistant = identify(ctx, event)
    tags = empty_tags()
    tags.person = PersonTag(person_id=person.id if person else None, known=person is not None,
                           level=person.global_level if person and person.confirmed_by_owner else 0)
    tags.from_owner, tags.to_assistant = owner, to_assistant
    return tags


def batch_tags(ctx, batch, events=None):
    if events is None:
        events = ctx.store.events.require_many(merged_event_ids(ctx, batch))
    last = events[-1]
    tags = initial_tags(ctx, last)
    # Only realtime prepends events from earlier batches. Never rewrite the last speaker or message.
    if tags.to_assistant or len(events) == 1 or not sender_key(last):
        return tags
    inherited = set(load(ctx, MERGED + batch.id, ()))
    if inherited and all(event_place(e) == batch.place_key and sender_key(e) == sender_key(last) for e in events):
        tags.to_assistant = any(_direct_identify(ctx, e)[2] for e in events if e.id in inherited)
    return tags


def stage_after(batch, stage):
    stages = [None, "A2", "B1", "B2", "B3", "B4"]
    if batch.stage not in stages:
        raise AgentError("invalid_request", "批次处理阶段无法识别")
    return stages.index(batch.stage) < stages.index(stage)
