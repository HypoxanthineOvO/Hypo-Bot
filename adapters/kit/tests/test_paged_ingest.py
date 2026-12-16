"""Exercise durable adapter delivery against the real Core ingress API."""
import asyncio
import json

import httpx
import pytest

from adapters.kit import push
from adapters.qq import create_app as create_qq
from adapters.qq.tests.conftest import write_config as qq_config
from adapters.qq.tests.fake_hypo_qq import bot_message
from adapters.wechat import create_app as create_wechat
from adapters.wechat.tests.conftest import write_config as wechat_config
from adapters.wechat.tests.fake_hypo_wechat import agent_message
from hypo_agent.core import create_app as create_core


@pytest.mark.parametrize('kind,create_adapter,write_config,raw_message', [
    ('qq', create_qq, qq_config, lambda i: bot_message(i, 'c2c:friend', 'friend', f'积压 {i}')),
    ('wechat', create_wechat, wechat_config, lambda i: agent_message(i, 'filehelper', 'friend', f'积压 {i}')),
])
async def test_page_one_reaches_core_before_page_eight_and_lost_ack_is_safe(
    tmp_path, demo_config, monkeypatch, kind, create_adapter, write_config, raw_message,
):
    core = create_core(demo_config, tmp_path / 'core')
    ctx = core.state.ctx
    settings, config = write_config(tmp_path, 'http://127.0.0.1:1', start_from='beginning', page_limit=1)
    uploads = []
    retry_clock = 100.0
    monkeypatch.setattr(push, 'monotonic', lambda: retry_clock)
    page_eight_started, release_eight = asyncio.Event(), asyncio.Event()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=core), base_url='http://core') as ingress:
        async def lose_first_ack(request):
            events = json.loads(request.content)['events']
            uploads.extend(event['dedup_key'] for event in events)
            response = await ingress.post(request.url.path, content=request.content, headers=request.headers)
            assert response.status_code == 200
            if len(uploads) == 1:
                raise httpx.ReadError('fixture lost ACK', request=request)
            return response

        async with httpx.AsyncClient(transport=httpx.MockTransport(lose_first_ack)) as http:
            app = create_adapter(config_dir=settings, data_dir=tmp_path / 'adapter',
                                 core_url='http://core', core_http=http, run_loop=False, env={},
                                 **{f'{kind}_config': config})
            adapter = app.state.adapter
            ctx.config.current.channels.channels.append(adapter.channels[kind])

            async def pages(cursor, limit):
                assert limit == 1
                number = int(cursor) + 1
                if number == 2:
                    assert ctx.store.events.list()[0].content[0].text == '积压 1'
                if number == 8:
                    page_eight_started.set()
                    await release_eight.wait()
                return {
                    'items': [{'id': str(number), 'type': 'message.created', 'accountId': kind,
                               'origin': 'live', 'payload': {'message': raw_message(number)}}],
                    'nextCursor': str(number), 'hasMore': number < 8,
                }

            async def health():
                accounts = {kind: {'state': 'live'}}
                return {'accounts': accounts} if kind == 'qq' else accounts

            async def directory(*args, **kwargs):
                for page in ():
                    yield page

            monkeypatch.setattr(adapter.source, 'events', pages)
            monkeypatch.setattr(adapter.source, 'health' if kind == 'qq' else 'accounts', health)
            monkeypatch.setattr(adapter.source, 'pages', directory)

            try:
                task = asyncio.create_task(adapter.step())
                try:
                    await asyncio.wait_for(page_eight_started.wait(), 5)
                    assert len(uploads) == 1
                    assert [event.content[0].text for event in ctx.store.events.list()] == ['积压 1']
                    assert len(adapter.store.pending(kind)) == 7
                    # Expire the retry cooldown while the source is still blocked.
                    retry_clock += 60
                    await adapter.flush()
                    assert len(ctx.store.events.list()) == 7
                    assert uploads.count(uploads[0]) == 2
                finally:
                    release_eight.set()
                    await asyncio.wait_for(task, 5)
                assert [event.content[0].text for event in ctx.store.events.list()] == [
                    f'积压 {number}' for number in range(1, 9)
                ]
                assert len(uploads) == 9
                assert not adapter.store.pending(kind)
            finally:
                await adapter.source.aclose()
                adapter.store.close()
                await ctx.close_http()
                ctx.store.close()
