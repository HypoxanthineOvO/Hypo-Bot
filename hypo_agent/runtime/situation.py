"""Compact, freshly computed summary of what is going on across every director line.

A director answering one conversation does not remember what its siblings (or its own
earlier sessions) just promised elsewhere. This summary is computed from SQLite when the
delivery context is prepared, so it survives session rebuilds and never depends on an old
model transcript. Visibility follows the audience of the conversation being answered:
the owner's private conversations see every line; any other place only sees work and
replies that belong to that same place.
"""
from datetime import timedelta

from hypo_agent.store.labels import has_never_labels, open_asks, registered_rule, unique
from hypo_agent.shared.paired_places import opaque_place_title, paired_assistant_place, paired_owner_place
from hypo_agent.shared.text_budget import fit_text
from hypo_agent.nodes import LANE_PREFIX
from hypo_agent.schema import SendRequest, Task
from hypo_agent.store.timeline import event_place

TASK_STATUS = {"running": "进行中", "waiting_owner": "等本人答复", "waiting_other": "等他人"}
REPLY_WINDOW = timedelta(hours=3)
SEND_PAGE, SEND_SCAN_LIMIT = 64, 512
MAX_TASKS, MAX_ASKS, MAX_REPLIES = 8, 6, 8
TEXT_CHARS = 90
NOTE = ("以下是核心刚从数据库现算的近况，不是你的记忆。回答前先核对；涉及刚发生或别的会话的细节，"
        "摘要不够就用 context.messages / archive.read 查原文，不要凭空补全。")


def audience_place(ctx, delivery):
    """The conversation whose audience will see this turn's answer, or None for internal work."""
    if delivery.reply_place:
        return delivery.reply_place
    seen, current = set(), delivery
    if (not delivery.events and not delivery.origin_dlv_id and (delivery.facts or {}).get("type") == "worker_report"):
        from hypo_agent.shared.provenance import _worker_origin_id
        task = ctx.store.tasks.get(delivery.facts.get("tsk_id"))
        origin = _worker_origin_id(ctx, task) if task else None
        current = ctx.store.deliveries.get(origin) if origin else None
    while current is not None and current.id not in seen and len(seen) < 8:
        seen.add(current.id)
        for event in reversed(current.events):
            if event.kind == "message" and (place := event_place(event)):
                return place
        if current.reply_place:
            return current.reply_place
        current = ctx.store.deliveries.get(current.origin_dlv_id) if current.origin_dlv_id else None
    if (delivery.facts or {}).get("type") == "worker_report":
        batch = ctx.store.batches.get(delivery.trace_id)
        return batch.place_key if batch else None
    return None


def task_place(ctx, task):
    return task_places(ctx, [task])[task.id]


def task_places(ctx, tasks):
    """Audience place of each task's originating delivery, loaded in a few batched reads."""
    import json
    store = ctx.store
    if not tasks:
        return {}
    keys = [f"worker:meta:{task.id}" for task in tasks]
    meta = dict(store.db.execute("SELECT key, value FROM meta WHERE key IN (SELECT value FROM json_each(?))",
                                 (json.dumps(keys),)).fetchall())
    origins = {}
    for task in tasks:
        try:
            data = json.loads(meta.get(f"worker:meta:{task.id}") or "null")
        except ValueError:
            data = None
        origin = (data.get("origin_dlv_id") or data.get("delivery_id") or data.get("dlv_id")
                  if isinstance(data, dict) else None)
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


def recent_sends(ctx, places, since):
    """Outward replies newest delivery first, paged by their actual send time in the journal.

    A send recovered late (an old request confirmed now) gets a fresh A4 entry, so it is ordered by
    when it really went out, not by when the request row was inserted.
    """
    import json
    store = ctx.store
    index = "ix_send_time" if places is None else "ix_send_place_time"
    params = [since.isoformat()]
    place_filter = ""
    if places is not None:
        place_filter = "AND p.place IN (SELECT value FROM json_each(?))"
        params.append(json.dumps(sorted(places)))
    statement = f"""SELECT s.data, p.place, p.at, p.topic
        FROM send_index p INDEXED BY {index} CROSS JOIN sends s
        WHERE p.status='sent' AND julianday(p.at) >= julianday(?) {place_filter}
          AND p.confirmed AND s.id=p.snd_id
          AND json_extract(s.data,'$.kind') IN ('say','file') AND json_extract(s.data,'$.from_node') <> 'core'
          AND s.id NOT GLOB 'snd_ack_*' AND s.id NOT GLOB 'snd_auto_sticker_*'
        ORDER BY julianday(p.at) DESC LIMIT ?"""
    cursor = store.db.execute(statement, (*params, SEND_SCAN_LIMIT))
    while rows := cursor.fetchmany(SEND_PAGE):
        items = store._timeline_send_items((SendRequest.model_validate_json(data), place, at, topic)
                                           for data, place, at, topic in rows)
        yield from (item for item in reversed(items) if item.at >= since)


def active_tasks(ctx, keep, limit, *, places=None):
    """Active tasks newest first, read in SQL pages; `keep(task)` filters, at most `limit` returned."""
    import json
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
        page = [Task.model_validate_json(row[0])
                for row in ctx.store.db.execute(statement, (*base_params, SEND_PAGE, offset)).fetchall()]
        if not page:
            break
        offset += len(page)
        resolved = task_places(ctx, page)
        found.extend((task, resolved[task.id]) for task in page if keep(task, resolved[task.id]))
    return found[:limit]


def _place_title(ctx, place_key):
    if not place_key:
        return "内部"
    if ctx.is_owner_place(place_key):
        return "本人私聊"
    place = ctx.store.places.get(place_key)
    if place and not opaque_place_title(place.title, place_key):
        return place.title
    return place_key


def _visible_to(ctx, labels, audience):
    for label in labels:
        rule = registered_rule(ctx.store, label) or ctx.gate.rule_for(label)
        if rule.never or rule.min_level > audience:
            return False
    return True


def recent_situation(ctx, node, delivery):
    """Return (summary dict or None, labels read while building it)."""
    if node.kind != "director":
        return None, []
    store = ctx.store
    enforce = ctx.config.current.gate.enforce_label_levels
    place = audience_place(ctx, delivery)
    if place is None and ctx.nodes.is_lane(node):
        # 群聊分道的会话只服务群聊；场所不明的派送（如全局规则广播）不给它全局视图。
        return None, []
    owner_view = ctx.is_owner_place(place) if place else True
    local = ({place, paired_owner_place(ctx, place), paired_assistant_place(ctx, place)} - {None}
             if place else set())
    card = store.places.get(place) if place else None
    audience = card.audience_level if card else 0
    names = {item.id: item.name for item in store.nodes.list(limit=None)}
    labels = []

    task_rows = []
    for task, where in active_tasks(ctx, lambda _task, where: owner_view or where in local, MAX_TASKS,
                                    places=None if owner_view else local):
        row = {"tsk_id": task.id, "title": fit_text(task.title, 60),
               "status": TASK_STATUS.get(task.status, task.status), "line": names.get(task.owner_node, task.owner_node)}
        if owner_view:
            row["place"] = _place_title(ctx, where)
            if task.last_note:
                row["note"] = fit_text(task.last_note, 60)
        task_rows.append(row)

    ask_rows = []
    # 本人私聊的派送已由 context.open_asks 带上未结请示（按指纹增量），这里只给没有会话上下文的内部派送补上。
    if owner_view and place is None:
        for ask, ask_labels, redacted in open_asks(store, node, enforce_labels=enforce)[:MAX_ASKS]:
            ask_rows.append({"code": ask.code, "line": ask.from_node_name or ask.from_node,
                             "question": fit_text(ask.question, TEXT_CHARS)})
            if not redacted:
                labels.extend(ask_labels)

    since = ctx.now() - REPLY_WINDOW
    completed = []
    if owner_view and any(key.startswith(LANE_PREFIX) for key in names):
        rows = store.db.execute("""
            SELECT data FROM tasks WHERE json_extract(data,'$.status')='done'
              AND json_extract(data,'$.owner_node') GLOB ?
              AND julianday(json_extract(data,'$.updated_at')) >= julianday(?)
            ORDER BY julianday(json_extract(data,'$.updated_at')) DESC LIMIT ?
            """, (LANE_PREFIX + "*", since.isoformat(), MAX_TASKS))
        tasks = [Task.model_validate_json(data) for data, in rows]
        places = task_places(ctx, tasks)
        completed = [{"tsk_id": task.id, "title": fit_text(task.title, 60),
                      "place": _place_title(ctx, places[task.id]), "note": fit_text(task.last_note, TEXT_CHARS),
                      "at": task.updated_at.astimezone(ctx.timezone()).strftime("%H:%M")} for task in tasks]

    replies = []
    for row in recent_sends(ctx, None if owner_view else local, since):
        send = row.send
        if not row.place_key or ctx.is_owner_place(row.place_key):
            continue
        if owner_view:
            private = enforce and has_never_labels(store, row.labels)
        else:
            private = not _visible_to(ctx, row.labels, audience)
        item = {"at": row.at.astimezone(ctx.timezone()).strftime("%H:%M"),
                "line": names.get(send.from_node, send.from_node),
                "text": "[含受限信息，未展开]" if private else fit_text(row.text, TEXT_CHARS)}
        if owner_view:
            item["place"] = _place_title(ctx, row.place_key)
        if not private:
            labels.extend(row.labels)
        replies.append(item)
        if len(replies) == MAX_REPLIES:
            break

    if not (task_rows or ask_rows or completed or replies):
        return None, []
    summary = {"scope": "全部主任线" if owner_view else "仅本会话", "note": NOTE}
    if task_rows:
        summary["active_tasks"] = task_rows
    if completed:
        summary["completed_tasks"] = completed
    if ask_rows:
        summary["open_asks"] = ask_rows
    if replies:
        summary["recent_replies"] = replies
    return summary, unique(labels)
