from fastapi import FastAPI
from hypo_agent.console.facets import facets
from hypo_agent.console.queries import traces
from hypo_agent.core.app import install_errors
from hypo_agent.schema import *


def test_all_facets_use_configured_human_names(ctx):
    channel = ctx.config.current.channels.channels[0]
    channel.title = '测试渠道'
    ctx.config.current.gate.info_class_names['custom'] = '自定义信息'
    result = facets(ctx)
    assert {item.id: item.name for item in result.channels}[channel.id] == '测试渠道'
    assert {item.id: item.name for item in result.info_classes}['custom'] == '自定义信息'
    assert {item.id: item.name for item in result.results} == TRACE_RESULT_NAMES
    assert {item.id: item.name for item in result.capabilities} == {
        item.id: item.title for item in ctx.config.current.capabilities.capabilities}
    assert {item.id: item.name for item in result.places}['console:owner'] == '控制台'
    for items in result.model_dump().values():
        assert all(set(item) == {'id', 'name'} for item in items)


def test_result_and_first_message_fields(ctx):
    batch = Batch(id=new_id('bat'), place_key='console:owner', event_ids=[], opened_at=ctx.now(), status='done')
    event = Event(id=new_id('evt'), bat_id=batch.id, kind='message', channel_id='console',
        dedup_key='console:test', occurred_at=ctx.now(), received_at=ctx.now(),
        sender=Sender(account='console-owner', display_name=ctx.owner().name),
        place=Place(id='owner', kind='direct', title='控制台'),
        content=[Content(type='text', text='第一段'), Content(type='text', text='第二段')])
    batch.event_ids.append(event.id)
    ctx.store.events.put(event)
    ctx.store.batches.put(batch)
    summary = traces(ctx, result='record_only').items[0]
    assert summary.first_text == '第一段\n第二段'
    assert summary.channel_name == '控制台' and summary.result == 'record_only'
    assert ctx.owner().name in summary.summary and '第一段' in summary.summary
    assert not traces(ctx, result='sent').items


def test_result_openapi_declared_once(ctx):
    app = FastAPI()
    install_errors(app)
    ctx.console.register(app)
    parameters = app.openapi()['paths']['/v1/console/traces']['get']['parameters']
    assert len([p for p in parameters if p['name'] == 'result']) == 1
