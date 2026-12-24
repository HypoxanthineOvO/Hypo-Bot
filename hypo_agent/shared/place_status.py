"""Shared read-only place status queries to avoid switchboard/followup/runtime cycles (Layer 0)."""
from __future__ import annotations

import json

from hypo_agent.schema import FollowUp, Task
from hypo_agent.shared.provenance import _worker_origin_id

FOLLOWUP_PREFIX = "followup:"
SEND_PAGE, SEND_SCAN_LIMIT = 64, 512


def _event_place(event) -> str | None:
    if not event.channel_id or not event.place:
        return None
    return f"{event.channel_id}:{event.place.id}"


def waiting_followups_in(ctx, place_key: str) -> list[FollowUp]:
    rows = ctx.store.db.execute(
        "SELECT m.value FROM followup_index f JOIN meta m ON m.key = ? || f.key "
        "WHERE f.status = 'waiting' AND f.place_key = ?",
        (FOLLOWUP_PREFIX, place_key),
    ).fetchall()
    return sorted((FollowUp.model_validate_json(r[0]) for r in rows), key=lambda item: (item.started_at, item.id))


def audience_place(ctx, delivery):
    """The conversation whose audience will see this turn's answer, or None for internal work."""
    if delivery.reply_place:
        return delivery.reply_place
    seen, current = set(), delivery
    if (not delivery.events and not delivery.origin_dlv_id and (delivery.facts or {}).get("type") == "worker_report"):
        task = ctx.store.tasks.get(delivery.facts.get("tsk_id"))
        origin = _worker_origin_id(ctx, task) if task else None
        current = ctx.store.deliveries.get(origin) if origin else None
    while current is not None and current.id not in seen and len(seen) < 8:
        seen.add(current.id)
        for event in reversed(current.events):
            if event.kind == "message" and (place := _event_place(event)):
                return place
        if current.reply_place:
            return current.reply_place
        current = ctx.store.deliveries.get(current.origin_dlv_id) if current.origin_dlv_id else None
    if (delivery.facts or {}).get("type") == "worker_report":
        batch = ctx.store.batches.get(delivery.trace_id)
        return batch.place_key if batch else None
    return None


def task_places(ctx, tasks):
    """Audience place of each task's originating delivery, loaded in a few batched reads."""
    store = ctx.store
    if not tasks:
        return {}
    keys = [f"worker:meta:{task.id}" for task in tasks]
    meta = dict(store.db.execute(
        "SELECT key, value FROM meta WHERE key IN (SELECT value FROM json_each(?))",
        (json.dumps(keys),),
    ).fetchall())
    origins = {}
    for task in tasks:
        try:
            data = json.loads(meta.get(f"worker:meta:{task.id}") or "null")
        except ValueError:
            data = None
        origin = (
            data.get("origin_dlv_id") or data.get("delivery_id") or data.get("dlv_id")
            if isinstance(data, dict) else None
        )
        origins[task.id] = origin if isinstance(origin, str) else None
    deliveries = store.deliveries.get_many({origin for origin in origins.values() if origin})
    missing = [task for task in tasks if origins[task.id] not in deliveries]
    batches = store.batches.get_many({task.trace_id for task in missing})
    places = {}
    for task in tasks:
        delivery = deliveries.get(origins[task.id])
        if delivery:
            places[task.id] = audience_place(ctx, delivery)
        else:
            batch = batches.get(task.trace_id)
            places[task.id] = batch.place_key if batch else None
    return places


def task_place(ctx, task):
    return task_places(ctx, [task])[task.id]


def active_tasks(ctx, keep, limit, *, places=None):
    """Active tasks newest first, read in SQL pages; ``keep(task, origin)`` filters."""
    if places is not None:
        statement = """SELECT t.data FROM tasks t
            LEFT JOIN meta wm ON wm.key = 'worker:meta:' || t.id
            LEFT JOIN deliveries d ON d.id = COALESCE(
                json_extract(wm.value,'$.origin_dlv_id'),
                json_extract(wm.value,'$.delivery_id'),
                json_extract(wm.value,'$.dlv_id'))
            LEFT JOIN batches b ON b.id = json_extract(t.data,'$.trace_id')
            WHERE json_extract(t.data,'$.status') IN ('running','waiting_owner','waiting_other')
              AND (COALESCE(json_extract(d.data,'$.reply_place'), json_extract(b.data,'$.place_key'))
                   IN (SELECT value FROM json_each(?))
                   OR (json_extract(d.data,'$.reply_place') IS NULL AND d.id IS NOT NULL))
            ORDER BY julianday(json_extract(t.data,'$.updated_at')) DESC LIMIT ? OFFSET ?"""
        base_params = (json.dumps(sorted(places)),)
    else:
        statement = """SELECT data FROM tasks WHERE json_extract(data,'$.status') IN ('running','waiting_owner','waiting_other')
            ORDER BY julianday(json_extract(data,'$.updated_at')) DESC LIMIT ? OFFSET ?"""
        base_params = ()
    found, offset = [], 0
    while len(found) < limit and offset < SEND_SCAN_LIMIT:
        page = [
            Task.model_validate_json(row[0])
            for row in ctx.store.db.execute(statement, (*base_params, SEND_PAGE, offset)).fetchall()
        ]
        if not page:
            break
        offset += len(page)
        resolved = task_places(ctx, page)
        found.extend((task, resolved[task.id]) for task in page if keep(task, resolved[task.id]))
    return found[:limit]
