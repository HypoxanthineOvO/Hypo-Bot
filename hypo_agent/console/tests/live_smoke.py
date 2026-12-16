"""用场景保留库核对真实 HTTP；只启动临时端口上的核心与模拟器。"""
import argparse
import asyncio
import json
from pathlib import Path
from hypo_agent.core import create_app
from hypo_agent.schema import *
from scenarios.framework import Harness, ROOT


async def prepare(harness):
    app = create_app(str(harness.config_dir), str(harness.data))
    ctx = app.state.ctx
    try:
        await ctx.gate.ask('system', 'core', AskOwnerArgs(question='是否保留演示记录？',
            context=AskContext(who=ctx.owner().name, where='控制台', quote='接口联调',
                               guess='供晚间集中答复'), options=['保留', '不保留'], urgency='nightly'))
        await ctx.gate.submit(SendRequest(id=new_id('snd'), trace_id='system', from_node='core',
            kind='notify_owner', target=OwnerTarget(owner_tier='nightly', topic='接口联调'),
            content=[SendContent(type='text', text='控制台全接口已接通')], content_hash=new_id('snd')))
    finally:
        await ctx.http.aclose()
        ctx.store.close()


def main(data_dir):
    harness = Harness(ROOT / 'scenarios' / 'project_progress', keep_data=data_dir)
    asyncio.run(prepare(harness))
    with harness as h:
        listing = h.get('/v1/console/traces')
        assert listing['items']
        detail = h.trace(listing['items'][0]['batch']['id'])
        assert detail['events'] and detail['journal']
        print(f"GET traces/detail：{len(listing['items'])} 批，详情 {len(detail['journal'])} 条流水账")
        for name in ('facets', 'overview', 'asks', 'digest'):
            value = h.get('/v1/console/' + name)
            assert value
            print(f'GET {name}：200，真实存储响应')
        open_asks = h.get('/v1/console/asks?status=open')['items']
        ask = next(a for a in open_asks if a['question'] == '是否保留演示记录？')
        answered = h.post(f"/v1/console/asks/{ask['id']}/answer", {'choice': '保留', 'note': '联调核对'})
        assert answered['ask']['answer']['via'] == 'console'
        print('POST answer：200，已持久化答复')
        sent = h.post('/v1/console/say', {'text': '请记录：控制台真实接口联调'})
        current = h.done(sent['bat_id'])
        assert any(j['module'] == 'H1' for j in current['journal'])
        print('POST say：200，信箱完整处理至批次完成')
        cursor = current['journal'][-2]['id']
        with h.client.stream('GET', h.core_url + '/v1/console/stream',
                headers={'Authorization': 'Bearer demo-console', 'Last-Event-ID': cursor}) as response:
            assert response.status_code == 200
            for line in response.iter_lines():
                if line.startswith('data: '):
                    entry = json.loads(line[6:])
                    assert entry['id'] != cursor
                    print('GET stream：200，Last-Event-ID 之后收到持久化记录')
                    break
    print('临时核心与模拟器均已停止')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('data_dir', type=Path)
    main(parser.parse_args().data_dir)
