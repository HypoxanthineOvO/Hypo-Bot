from collections import defaultdict
from .presentation import ordered


TRACE_TABLES = ('journal', 'deliveries', 'sends', 'asks', 'cap_calls', 'tasks')


def selected_rows(repository, ids, field='id'):
    if not ids:
        return []
    column = 'id' if field == 'id' else f"json_extract(data,'$.{field}')"
    # SQLite builds can limit the number of bind parameters to 999.
    ids = tuple(ids)
    result = []
    for start in range(0, len(ids), 900):
        window = ids[start:start + 900]
        placeholders = ','.join('?' for _ in window)
        rows = repository.store.db.execute(
            f'SELECT data FROM {repository.table} WHERE {column} IN ({placeholders}) ORDER BY rowid',
            window,
        )
        result.extend(repository.model.model_validate_json(row[0]) for row in rows)
    return result


class TraceIndex:
    def __init__(self, ctx, batches):
        batch_ids = tuple(batch.id for batch in batches)
        event_ids = dict.fromkeys(id for batch in batches for id in batch.event_ids)
        self.events = dict(event_ids)
        self.events.update((event.id, event) for event in selected_rows(ctx.store.events, event_ids))
        for name in TRACE_TABLES:
            groups = defaultdict(list)
            for item in selected_rows(getattr(ctx.store, name), batch_ids, 'trace_id'):
                groups[item.trace_id].append(item)
            if name == 'journal':
                for trace_id, entries in groups.items():
                    groups[trace_id] = ordered(entries)
            setattr(self, name, groups)

    def batch_events(self, batch):
        return sorted((self.events[id] for id in batch.event_ids if self.events[id] is not None),
                      key=lambda event: (event.received_at, event.id))


def references(view, batch, index, events):
    journal = index.journal[batch.id]
    node_ids = [j.refs.node_id for j in journal if j.refs.node_id]
    person_ids = [j.refs.person_id for j in journal if j.refs.person_id]
    if batch.tags:
        if batch.tags.person.person_id:
            person_ids.append(batch.tags.person.person_id)
        node_ids.extend(n.node_id for n in batch.tags.owner_node)
        if batch.tags.route.node_id:
            node_ids.append(batch.tags.route.node_id)
    node_ids.extend(d.node_id for d in index.deliveries[batch.id])
    node_ids.extend(item.from_node for name in ('sends', 'asks', 'cap_calls')
                    for item in getattr(index, name)[batch.id] if item.from_node != 'core')
    node_ids.extend(task.owner_node for task in index.tasks[batch.id])
    for event in events:
        target = (event.payload or {}).get('to')
        if isinstance(target, str) and target:
            node_ids.append(target)
        if event.sender:
            person_ids.extend(view.account_people.get((event.channel_id, event.sender.account), ()))
    return list(dict.fromkeys(node_ids)), list(dict.fromkeys(person_ids))
