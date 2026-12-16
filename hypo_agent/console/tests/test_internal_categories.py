import pytest
from hypo_agent.console.facets import facets
from hypo_agent.console.queries import traces
from hypo_agent.console.tests.test_display_fixes import internal_batch
from hypo_agent.console.tests.test_filters import tags
from hypo_agent.console.tests.test_http import client
from hypo_agent.console.tests.test_unjudged_category import batch_with_route

EVENTS = [('timer', {'type': 'digest'}), ('timer', {'type': 'ask_expire'}),
          ('timer', {'type': 'task_due'}), ('timer', {'type': 'schedule'}),
          ('member_joined', {}), ('task_report', {}), ('system', {})]


@pytest.mark.parametrize(('kind', 'payload'), EVENTS)
@pytest.mark.parametrize('status', ['done', 'routed', 'waiting_judge'])
def test_every_non_message_category_is_internal_despite_tags_or_status(ctx, kind, payload, status):
    batch = internal_batch(ctx, payload, kind=kind)
    batch.status = status
    batch.tags = tags(ctx, 'unknown', ctx.owner().id, ctx.nodes.director().id)
    batch.tags.route.reason = '未经判断，先交主任'
    ctx.store.batches.put(batch)
    result = traces(ctx, category='internal')
    assert [item.batch.id for item in result.items] == [batch.id]
    assert result.items[0].category_name == '系统内部'
    assert not traces(ctx, category='unknown').items
    assert not traces(ctx, category='unjudged').items
    assert ctx.store.batches.require(batch.id).tags.matter.category == 'unknown'


@pytest.mark.asyncio
async def test_message_and_internal_categories_are_disjoint_through_http(client, ctx):
    internal = [internal_batch(ctx, payload, kind=kind).id for kind, payload in EVENTS]
    queued = batch_with_route(ctx, 'waiting_judge', 'hold', '等待补判')
    unjudged = batch_with_route(ctx, 'routed', 'director', '未经判断，先交主任')
    for category, expected, name in [('internal', internal, '系统内部'),
            ('unknown', [queued.id], '暂未判断'), ('unjudged', [unjudged.id], '未经判断')]:
        response = await client.get('/v1/console/traces', params={'category': category})
        assert response.status_code == 200
        assert {item['batch']['id'] for item in response.json()['items']} == set(expected)
        assert all(item['category_name'] == name for item in response.json()['items'])
    assert sum(item.id == 'internal' and item.name == '系统内部' for item in facets(ctx).categories) == 1
