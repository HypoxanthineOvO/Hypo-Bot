from datetime import timedelta
import httpx
import pytest
from fastapi import FastAPI
from hypo_agent.core.app import install_errors
from hypo_agent.schema import *


@pytest.fixture
async def client(ctx):
    app = FastAPI()
    install_errors(app)
    ctx.console.register(app)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test',
        headers={'Authorization': f'Bearer {ctx.config.current.runtime.console_token}'}) as client:
        yield client


@pytest.fixture
def ask(ctx):
    ask = Ask(id=new_id('ask'), code=12, trace_id=new_id('bat'), from_node=ctx.nodes.director().id,
        question='可以继续吗？', context=AskContext(who=ctx.owner().id, where='控制台',
        quote='请继续', guess='需要你的确认'), options=['同意', '拒绝'], urgency='nightly',
        expires_at=ctx.now() + timedelta(hours=1))
    ctx.store.asks.put(ask)
    return ask


@pytest.mark.asyncio
async def test_read_endpoints_and_uniform_errors(client, ctx, ask):
    for path in ('traces', 'facets', 'asks', 'digest', 'overview'):
        response = await client.get('/v1/console/' + path)
        assert response.status_code == 200, response.text
    response = await client.get('/v1/console/asks?status=open')
    assert response.json()['items'][0]['code'] == 12
    assert response.json()['items'][0]['context']['who'] == ctx.owner().name
    assert not (await client.get('/v1/console/asks?status=answered')).json()['items']
    for path in ('traces?limit=0', 'traces?before=unknown', 'traces?result=wrong', 'asks?status=wrong'):
        response = await client.get('/v1/console/' + path)
        assert response.status_code == 400
        assert response.json()['code'] == 'invalid_request'
        assert response.json()['retryable'] is False
    assert (await client.get('/v1/console/traces/missing')).status_code == 404


@pytest.mark.asyncio
async def test_console_say_uses_inbox(client, ctx):
    assert (await client.post('/v1/console/say', json={'text': '   '})).status_code == 400
    response = await client.post('/v1/console/say', json={'text': '  请记录这件事  '})
    assert response.status_code == 200
    value = response.json()
    event = ctx.store.events.require(value['evt_id'])
    assert event.channel_id == 'console' and event.bat_id == value['bat_id']
    assert event.content[0].text == '请记录这件事'
    detail = await client.get('/v1/console/traces/' + value['bat_id'])
    assert detail.status_code == 200
    assert any(j['module'] == 'H1' for j in detail.json()['journal'])
    item = (await client.get('/v1/console/traces')).json()['items'][0]
    assert item['batch']['id'] == value['bat_id']
    assert item['result'] == 'in_progress' and item['first_text'] == '请记录这件事'
    assert (await client.get('/v1/console/traces?result=in_progress')).json()['items']
    assert not (await client.get('/v1/console/traces?result=sent')).json()['items']


@pytest.mark.asyncio
async def test_answer_calls_gate(client, ctx, ask):
    url = f'/v1/console/asks/{ask.id}/answer'
    assert (await client.post(url, json={'choice': '不存在'})).status_code == 400
    response = await client.post(url, json={'choice': '同意', 'note': '按原方案'})
    assert response.status_code == 200
    assert response.json()['ask']['answer'] == {'choice': '同意', 'note': '按原方案', 'via': 'console'}
    assert ctx.store.asks.require(ask.id).status == 'answered'
    assert (await client.post('/v1/console/asks/missing/answer', json={'choice': '同意'})).status_code == 404


@pytest.mark.asyncio
async def test_every_endpoint_requires_console_token(client):
    endpoints = [('GET', path, None) for path in ('traces', 'traces/missing', 'facets',
                 'asks', 'digest', 'overview', 'stream')]
    endpoints += [('POST', 'say', {'text': '你好'}),
                  ('POST', 'asks/missing/answer', {'choice': '同意'})]
    for authorization in ('', 'Bearer wrong'):
        for method, path, body in endpoints:
            response = await client.request(method, '/v1/console/' + path, json=body,
                                            headers={'Authorization': authorization})
            assert response.status_code == 401
            assert response.json()['code'] == 'unauthorized'
    assert (await client.get('/v1/console/stream', headers={'Last-Event-ID': 'missing'})).status_code == 400


@pytest.mark.asyncio
async def test_digest_groups_unsent_items_and_nightly_asks(client, ctx, ask):
    traces_by_send = {}
    for topic in ('项目', '想法', '项目'):
        snd_id, bat_id = new_id('snd'), new_id('bat')
        traces_by_send[snd_id] = bat_id
        ctx.store.sends.put(SendRequest(id=snd_id, trace_id=bat_id, from_node='core', kind='notify_owner',
            target=OwnerTarget(owner_tier='nightly', topic=topic), content=[], content_hash='测试哈希',
            status='deferred'))
        ctx.store.digest.put(DigestItem(snd_id=snd_id, topic=topic, text='已记下这件事',
                                       from_node=ctx.nodes.director().id, created_at=ctx.now()))
    ctx.store.digest.put(DigestItem(snd_id=new_id('snd'), topic='已发', text='不要再出现',
        from_node='core', created_at=ctx.now(), sent_at=ctx.now()))
    response = (await client.get('/v1/console/digest')).json()
    assert len(response['items']) == 3
    assert all(item['trace_id'] == traces_by_send[item['snd_id']] for item in response['items'])
    assert response['text'].count('项目\n') == 1
    assert '#12 可以继续吗？' in response['text']
    assert response['asks'][0]['code'] == 12
    assert '不要再出现' not in response['text']


@pytest.mark.asyncio
async def test_stream_without_cursor_defaults_to_latest_tail(client, ctx, monkeypatch):
    first = ctx.log('system', 'H2', 'error', '更早历史')
    second = ctx.log('system', 'H2', 'error', '最新一条')
    orig_wait = ctx.shutdown_requested.wait

    async def stop_after_first_batch():
        ctx.shutdown_requested.set()
        return await orig_wait()

    monkeypatch.setattr(ctx.shutdown_requested, 'wait', stop_after_first_batch)
    response = await client.get('/v1/console/stream')
    assert response.status_code == 200
    assert f'id: {second.id}\n' in response.text
    assert first.id not in response.text
