from datetime import timedelta
from pathlib import Path
import yaml
import pytest
from hypo_agent.console.facets import facets
from hypo_agent.console.queries import traces
from hypo_agent.console.tests.test_filters import tags
from hypo_agent.console.tests.test_http import client
from hypo_agent.schema import Batch, new_id


def batches(ctx):
    selected = []
    for index, module in enumerate(('B2', 'B3', 'B2', 'B2')):
        batch = Batch(id=new_id('bat'), event_ids=[], place_key='internal', status='done',
            opened_at=ctx.now() + timedelta(seconds=index),
            tags=tags(ctx, 'question', ctx.owner().id, ctx.nodes.director().id))
        ctx.store.batches.put(batch)
        ctx.log(batch.id, module, 'judge', '完成判断')
        if module == 'B2':
            selected.append(batch.id)
    return selected


def test_module_filter_combines_with_other_filters_and_paginates(ctx):
    selected = batches(ctx)
    args = dict(module='B2', category='question', person=ctx.owner().id,
                node=ctx.nodes.director().id, outcome='ok', result='record_only', limit=2)
    first = traces(ctx, **args)
    second = traces(ctx, before=first.next_before, **args)
    assert [item.batch.id for item in first.items + second.items] == selected[::-1]
    assert first.next_before and second.next_before is None
    assert traces(ctx, module='missing').items == []


@pytest.mark.asyncio
async def test_module_http_filter_and_single_openapi_parameter(client, ctx):
    selected = batches(ctx)
    response = await client.get('/v1/console/traces?module=B2')
    assert [item['batch']['id'] for item in response.json()['items']] == selected[::-1]
    document = (await client.get('/openapi.json')).json()
    params = document['paths']['/v1/console/traces']['get']['parameters']
    assert len([item for item in params if item['name'] == 'module']) == 1


def test_module_facets_use_current_inventory_names_and_core(ctx, tmp_path):
    data = yaml.safe_load(Path(ctx.config.current.runtime.modules_path).read_text())
    data['模块'][0]['名称'] = '清单里的收消息'
    path = tmp_path / 'modules.yaml'
    path.write_text(yaml.safe_dump(data, allow_unicode=True))
    ctx.config.current.runtime.modules_path = str(path)
    names = {item.id: item.name for item in facets(ctx).modules}
    assert names == {**{item['id']: item['名称'] for item in data['模块']}, 'core': '核心程序'}
