import pytest
from hypo_agent.console.facets import facets
from hypo_agent.console.queries import traces
from hypo_agent.console.tests.test_filters import tags
from hypo_agent.schema import Batch, Event, new_id


def batch_with_route(ctx, status, action, reason):
    node, owner = ctx.nodes.director(), ctx.owner()
    batch = Batch(id=new_id('bat'), event_ids=[], place_key='internal', opened_at=ctx.now(), status=status,
                  tags=tags(ctx, 'unknown', owner.id, node.id))
    batch.tags.route.action, batch.tags.route.reason = action, reason
    event = Event(id=new_id('evt'), kind='message', bat_id=batch.id, dedup_key=new_id('evt'),
                  occurred_at=ctx.now(), received_at=ctx.now())
    batch.event_ids.append(event.id)
    ctx.store.events.put(event)
    ctx.store.batches.put(batch)
    return batch


@pytest.mark.parametrize('action', ['direct', 'director'])
def test_routed_without_judging_has_distinct_filterable_category(ctx, action):
    handed = batch_with_route(ctx, 'routed', action, '判断器不可用，未经判断，先交办')
    queued = batch_with_route(ctx, 'waiting_judge', 'hold', '判断器不可用，等待补判')
    selected = traces(ctx, category='unjudged')
    assert [item.batch.id for item in selected.items] == [handed.id]
    assert selected.items[0].category_name == '未经判断'
    assert selected.items[0].batch.tags.matter.category == 'unknown'
    assert [item.batch.id for item in traces(ctx, category='unknown').items] == [queued.id]
    options = {item.id: item.name for item in facets(ctx).categories}
    assert options['unknown'] == '暂未判断' and options['unjudged'] == '未经判断'


@pytest.mark.parametrize(('status', 'action', 'reason'), [
    ('waiting_judge', 'hold', '未经判断，等待补判'),
    ('routed', 'director', '归属尚不明确，交主任处理'),
])
def test_unknown_category_needs_explicit_handoff_evidence(ctx, status, action, reason):
    batch_with_route(ctx, status, action, reason)
    assert traces(ctx).items[0].category_name == '暂未判断'
    assert traces(ctx, category='unjudged').items == []
