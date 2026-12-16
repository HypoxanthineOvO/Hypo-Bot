from hypo_agent.schema import *
from .presentation import Presentation
from .index import TRACE_TABLES, TraceIndex, references, selected_rows
from .summaries import result_of, describe
from .health import NAMES
from .facets import facets
from .names import node_catalog
from .categories import category_of


# Pydantic writes ISO timestamps with an optional six-digit fraction and a UTC
# suffix or numeric offset. Integer microseconds preserve ordering below SQLite's
# date-function precision and support offsets greater than 14 hours.
BATCH_ORDER_SQL = """
WITH times AS (
    SELECT id, json_extract(data,'$.opened_at') AS stamp FROM batches
), sortable AS (
    SELECT id,
           (unixepoch(substr(stamp,1,19)) -
            CASE WHEN substr(stamp,-1) = 'Z' THEN 0 ELSE
                (CASE WHEN substr(stamp,-6,1) = '-' THEN -1 ELSE 1 END) *
                (CAST(substr(stamp,-5,2) AS INTEGER) * 3600 + CAST(substr(stamp,-2) AS INTEGER) * 60)
            END) * 1000000 +
           CASE WHEN substr(stamp,20,1) = '.' THEN CAST(substr(stamp,21,6) AS INTEGER) ELSE 0 END
           AS opened
    FROM times
)
"""


def batch_windows(repository, before, size, module, outcome):
    db = repository.store.db
    filters, values = [], []
    if before:
        cursor = db.execute(BATCH_ORDER_SQL + "SELECT opened, id FROM sortable WHERE id=?", (before,)).fetchone()
        if cursor is None:
            raise AgentError('invalid_request', '分页位置不存在，请重新加载批次列表')
        filters.append('(opened, id) < (?, ?)')
        values.extend(cursor)
    for field, value in (('module', module), ('outcome', outcome)):
        if value:
            filters.append("EXISTS (SELECT 1 FROM journal j WHERE json_extract(j.data,'$.trace_id')=sortable.id "
                           f"AND json_extract(j.data,'$.{field}')=?)")
            values.append(value)
    where = ' WHERE ' + ' AND '.join(filters) if filters else ''
    rows = db.execute(BATCH_ORDER_SQL + 'SELECT id FROM sortable' + where +
                      ' ORDER BY opened DESC, id DESC', values)
    while window := rows.fetchmany(size):
        ids = [id for id, in window]
        batches = {batch.id: batch for batch in selected_rows(repository, ids)}
        yield [batches[id] for id in ids]


def traces(ctx, before=None, limit=20, category=None, node=None, person=None, outcome=None,
           result=None, module=None):
    if result is not None and result not in TRACE_RESULT_NAMES:
        raise AgentError('invalid_request', '批次结果不正确')
    view, items = Presentation(ctx), []
    node_names = node_catalog(ctx, view.nodes.values())
    node_filter = {node} if node else set()
    director = next((item for item in view.nodes.values() if item.kind == 'director'), None)
    if director and node in {'director', director.id}:
        node_filter = {'director', director.id}
    size = max(limit + 1, 32) if category or node or person or result else limit + 1
    for batches in batch_windows(ctx.store.batches, before, size, module, outcome):
        index = TraceIndex(ctx, batches)
        view.events = index.events
        matches = []
        for batch in batches:
            batch_events = index.batch_events(batch)
            if category and category_of(ctx, batch, batch_events)[0] != category:
                continue
            node_ids, person_ids = references(view, batch, index, batch_events)
            if (node and not node_filter.intersection(node_ids)) or (person and person not in person_ids):
                continue
            sends, pending_asks = index.sends[batch.id], index.asks[batch.id]
            deliveries = index.deliveries[batch.id]
            batch_result = result_of(batch, deliveries, sends, pending_asks, index.cap_calls[batch.id])
            if result is not None and batch_result != result:
                continue
            matches.append((batch, batch_events, node_ids, person_ids, batch_result))
            if len(items) + len(matches) > limit:
                break
        remaining = limit - len(items)
        view.detail_names.load_traces(batch.id for batch, *_ in matches[:remaining])
        for batch, batch_events, node_ids, person_ids, batch_result in matches[:remaining]:
            entries = index.journal[batch.id]
            outcomes = list(dict.fromkeys(j.outcome for j in entries))
            sends, pending_asks, deliveries = index.sends[batch.id], index.asks[batch.id], index.deliveries[batch.id]
            display = describe(ctx, view, batch, batch_events, person_ids, batch_result, deliveries,
                               journal=entries)
            steps = [TraceStep(module=j.module, module_name=NAMES.get(j.module, '核心程序'),
                action=j.action, summary=view.model(j).summary, outcome=j.outcome, confidence=j.confidence, at=j.at)
                     for j in entries]
            items.append(TraceSummary(batch=view.model(batch), **display,
                last_at=entries[-1].at if entries else batch.opened_at, outcomes=outcomes,
                node_ids=node_ids, person_ids=person_ids,
                node_names=list(dict.fromkeys(node_names.get(id, '未登记的节点') for id in node_ids)),
                steps=steps, has_blocked_sends=any(s.status == 'blocked' for s in sends),
                has_unsent_sends=any(s.status not in {'sent', 'relayed'} for s in sends),
                has_open_asks=any(a.status == 'open' for a in pending_asks)))
        if len(matches) > remaining:
            return TracesResponse(items=items, next_before=items[-1].batch.id)
    return TracesResponse(items=items, next_before=None)


def trace(ctx, bat_id):
    batch = ctx.store.batches.require(bat_id)
    index = TraceIndex(ctx, [batch])
    if any(event is None for event in index.events.values()):
        raise AgentError('not_found', '记录不存在')
    view = Presentation(ctx, events=index.events)
    result = TraceResponse(batch=batch, events=index.batch_events(batch),
                           **{name: getattr(index, name)[bat_id] for name in TRACE_TABLES})
    return view.model(result)
