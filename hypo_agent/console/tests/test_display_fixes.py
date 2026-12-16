from hypo_agent.console.queries import traces
from hypo_agent.console.facets import facets
from hypo_agent.schema import Batch, Event, NodeCard, new_id


def internal_batch(ctx, payload, kind='timer', dedup_key=None):
    batch = Batch(id=new_id('bat'), event_ids=[], place_key='internal', opened_at=ctx.now(), status='done')
    event = Event(id=new_id('evt'), kind=kind, dedup_key=dedup_key or new_id('evt'), payload=payload,
                  occurred_at=ctx.now(), received_at=ctx.now(), bat_id=batch.id)
    batch.event_ids.append(event.id)
    ctx.store.events.put(event)
    ctx.store.batches.put(batch)
    return batch


def test_core_director_and_archived_names_match_facets(ctx):
    archived = NodeCard(id=new_id('nd'), name='原来的项目部', kind='manager', scope='旧项目', state='archived')
    ctx.store.nodes.put(archived)
    for target in ('core', 'director', archived.id, 'nd_no_record'):
        internal_batch(ctx, {'type': 'schedule', 'to': target})
    expected = {'core': '核心程序', 'director': ctx.nodes.director().name,
                archived.id: '原来的项目部（已归档）', 'nd_no_record': '未登记的节点'}
    listed = {item.batch.id: item for item in traces(ctx).items}
    available = {item.id: item.name for item in facets(ctx).nodes}
    assert 'director' not in available
    assert available[ctx.nodes.director().id] == expected['director']
    assert all(available[id] == name for id, name in expected.items() if id != 'director')
    for item in listed.values():
        assert item.node_names == [expected[item.node_ids[0]]]
        assert all(name in available.values() for name in item.node_names)
        assert '已归档节点' not in item.node_names
    assert len(traces(ctx, node='core').items) == 1
    assert len(traces(ctx, node='director').items) == 1
    batch = internal_batch(ctx, {'type': 'schedule', 'to': 'director'})
    ctx.log(batch.id, 'B4', 'route', '交主任处理', refs={'node_id': ctx.nodes.director().id})
    assert traces(ctx, node='director').items[0].node_names == [ctx.nodes.director().name]


def test_unjudged_category_is_consistent_and_filterable(ctx):
    batch = internal_batch(ctx, {}, kind='message')
    batch.status = 'waiting_judge'
    ctx.store.batches.put(batch)
    item = traces(ctx, category='unknown').items[0]
    category = next(item for item in facets(ctx).categories if item.id == 'unknown')
    assert item.category_name == category.name == '暂未判断'
    assert item.result == 'waiting_judge'
    from hypo_agent.console.tests.test_filters import tags
    ctx.config.current.judges.categories['unknown'] = '尚未分类'
    batch.tags = tags(ctx, 'unknown', ctx.owner().id, ctx.nodes.director().id)
    ctx.store.batches.put(batch)
    assert traces(ctx, category='unknown').items[0].category_name == '暂未判断'
