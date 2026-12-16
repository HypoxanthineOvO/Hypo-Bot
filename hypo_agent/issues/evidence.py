from pathlib import Path
import re
import subprocess

from hypo_agent.schema import AgentError, IssueEvidence
from .privacy import sanitize


def git_sha() -> str | None:
    try:
        result = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
            cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=2, check=True)
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return None
    value = result.stdout.strip()
    return value if re.fullmatch(r"[0-9a-f]{4,64}", value) else None


def event_text(event) -> list[str]:
    parts = [part.text for part in event.content if part.text]
    transcript = event.enrich.transcript
    if transcript and transcript.text and transcript.text not in parts:
        parts.append(transcript.text)
    return parts


def batch_events(store, batch):
    return [event for eid in batch.event_ids if (event := store.events.get(eid)) is not None]


def recent_batch(store, place_key, query, exclude_bat_id):
    rows = store.db.execute(
        """SELECT id FROM batches
           WHERE (? IS NULL OR json_extract(data,'$.place_key') = ?)
             AND (? IS NULL OR id <> ?)
           ORDER BY julianday(json_extract(data,'$.opened_at')) DESC, rowid DESC""",
        (place_key, place_key, exclude_bat_id, exclude_bat_id))
    needle = (query or "").strip().casefold()
    for (batch_id,) in rows:
        batch = store.batches.require(batch_id)
        events = [event for event in batch_events(store, batch)
                  if event.kind == "message" and event.disposition == "accepted" and not event.passive_system]
        if events and (not needle or any(needle in text.casefold() for e in events for text in event_text(e))):
            return batch
    return None


def delivery_batch_id(delivery):
    if delivery is None:
        return None
    batch_ids = {event.bat_id for event in delivery.events}
    return next(iter(batch_ids)) if len(batch_ids) == 1 else None


def trace_batch_ids(store, trace, delivery):
    if store.batches.get(trace):
        return {trace}
    if delivery:
        return {event.bat_id for event in delivery.events}
    batch_ids = {event.bat_id for item in store.deliveries.list(trace_id=trace, limit=None)
                 for event in item.events}
    if not batch_ids:
        for entry in store.journal.list(trace_id=trace, limit=None):
            if entry.evt_id and (event := store.events.get(entry.evt_id)):
                batch_ids.add(event.bat_id)
    return batch_ids


def scope_entries(store, trace, batch, delivery):
    trace_ids = {trace, batch.id if batch else None} - {None}
    entries = []
    for trace_id in trace_ids:
        if trace_id != "system":
            entries.extend(store.journal.list(trace_id=trace_id, limit=None))
        elif delivery:
            # "system" is shared by unrelated deliveries. Only follow this delivery and its sends.
            send_ids = {send.id for send in store.sends.list(trace_id=trace_id, dlv_id=delivery.id, limit=None)}
            entries.extend(entry for entry in store.journal.list(trace_id=trace_id, limit=None)
                           if entry.refs.dlv_id == delivery.id or entry.refs.snd_id in send_ids)
    return sorted(entries, key=lambda entry: (entry.at, entry.id))


def snapshot(entry):
    return {**entry.detail, "module": entry.module, "action": entry.action, "summary": entry.summary,
            "outcome": entry.outcome, "at": entry.at.isoformat(), "config_version": entry.config_version,
            "refs": entry.refs.model_dump(exclude_none=True)}


def capture_evidence(ctx, *, trace_id=None, bat_id=None, dlv_id=None, place_key=None, query=None,
                     exclude_bat_id=None) -> IssueEvidence:
    store = ctx.store
    delivery = store.deliveries.require(dlv_id) if dlv_id else None
    if delivery and trace_id and delivery.trace_id != trace_id:
        raise AgentError("invalid_request", "派送与现场流水账不匹配")
    trace = trace_id or (delivery.trace_id if delivery else None)
    if trace == "system" and delivery is None:
        raise AgentError("invalid_request", "系统流水账需要提供具体派送编号")
    linked_ids = trace_batch_ids(store, trace, delivery) if trace else set()
    if bat_id and trace and bat_id not in linked_ids:
        raise AgentError("invalid_request", "两条现场引用指向不同批次")
    if bat_id:
        batch = store.batches.require(bat_id)
    elif len(linked_ids) == 1:
        batch = store.batches.get(next(iter(linked_ids)))
    elif not trace:
        batch = recent_batch(store, place_key, query, exclude_bat_id)
    else:
        batch = None
    if place_key and batch and place_key != batch.place_key:
        raise AgentError("invalid_request", "场所和现场批次不匹配")

    trace = trace or (batch.id if batch else None)
    entries = scope_entries(store, trace, batch, delivery)
    if trace and not (batch or delivery or entries or
                      store.deliveries.list(trace_id=trace, limit=1)):
        raise AgentError("not_found", "未找到关联流水账")

    events = batch_events(store, batch) if batch else []
    if not events and delivery:
        events = [store.events.get(event.id) or event for event in delivery.events]
    messages = [event for event in events if event.kind == "message"]
    place_key = (batch.place_key if batch else place_key) or (delivery.reply_place if delivery else None)
    place = store.places.get(place_key) if place_key else None
    place_title = next((e.place.title for e in messages if e.place), None) or (place.title if place else None)
    routes = [entry for entry in entries if entry.module == "B4" and entry.action == "route"]
    route = next((entry for entry in reversed(routes) if entry.detail.get("kind") == "route"),
                 routes[-1] if routes else None)
    if dlv_id is None and route:
        dlv_id = route.refs.dlv_id
    if dlv_id is None and trace and trace != "system":
        related = store.deliveries.list(trace_id=trace, limit=2)
        if len(related) == 1:
            dlv_id = related[0].id
    judges = [snapshot(entry) for entry in entries if entry.module in ("B2", "B3")
              and entry.action == "judge" and entry.detail.get("question_id")]
    errors = [snapshot(entry) for entry in entries
              if (entry.action in ("tool_call", "capability", "send")
                  or (entry.action == "error" and entry.module in ("A4", "E1", "E2", "E5")))
              and (entry.outcome in ("failed", "blocked") or entry.detail.get("error"))]
    fields = {
        "trace_id": trace, "bat_id": batch.id if batch else delivery_batch_id(delivery), "dlv_id": dlv_id,
        "channel_id": next((e.channel_id for e in events if e.channel_id), None)
            or (place_key.partition(":")[0] if place_key else None),
        "place_key": place_key, "place_title": place_title,
        "speaker": next((e.sender.display_name for e in reversed(messages) if e.sender), None),
        "raw_messages": ["\n".join(parts) for event in messages if (parts := event_text(event))],
        "judge_summary": judges, "route_summary": snapshot(route) if route else None, "tool_errors": errors,
        "config_version": ctx.config.version, "git_sha": git_sha(),
    }
    return IssueEvidence(**sanitize(ctx, fields, batch.id if batch else trace), captured_at=ctx.now())
