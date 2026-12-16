from datetime import timedelta
from hypo_agent.console.actions import digest
from hypo_agent.console.presentation import Presentation, asks
from hypo_agent.console.queries import trace
from hypo_agent.schema import *


def setup_file_send(ctx):
    batch = Batch(id=new_id('bat'), event_ids=[], place_key='console:owner', opened_at=ctx.now(), status='done')
    ctx.store.batches.put(batch)
    file = FileRef(id=new_id('fil'), path='demo/report.pdf', name='项目进展报告.pdf',
                   mime='application/pdf', size=10, origin=new_id('evt'))
    ctx.store.files.put(file)
    send = SendRequest(id=new_id('snd'), trace_id=batch.id, from_node='core', kind='file',
        target=OwnerTarget(owner_tier='nightly', topic='项目'), content=[SendContent(type='file', file_id=file.id),
        SendContent(type='file', file_id='fil_missing')], content_hash='测试哈希', status='waiting_ask')
    ctx.store.sends.put(send)
    ask = Ask(id=new_id('ask'), code=15, trace_id=batch.id, from_node='core', question='是否发送报告？',
        context=AskContext(who='你', where='控制台', quote='请看报告', guess='需要你的同意'),
        options=['同意', '拒绝'], urgency='nightly', blocks=SendBlock(snd_id=send.id),
        expires_at=ctx.now() + timedelta(hours=1))
    ctx.store.asks.put(ask)
    return batch, file, send, ask


def test_detail_and_blocked_send_have_filename_without_mutating_store(ctx):
    batch, file, send, ask = setup_file_send(ctx)
    current = trace(ctx, batch.id)
    blocked = next(item for item in current.sends if item.id == current.asks[0].blocks.snd_id)
    assert blocked.content[0].text == file.name
    assert blocked.content[1].text is None
    listed = asks(ctx, 'open')[0]
    assert listed.blocks.snd_id == send.id
    assert ctx.store.sends.require(send.id).content[0].text is None
    assert ctx.store.asks.require(ask.id).context.quote == '请看报告'


def test_legacy_detail_file_content_is_not_rewritten(ctx):
    batch, file, send, _ = setup_file_send(ctx)
    entry = ctx.entry(batch.id, 'E2', 'ask', '请你审阅附件', detail={'blocked_send': send.model_dump()})
    result = Presentation(ctx).model(entry)
    assert result.detail['blocked_send']['content'][0]['text'] is None
    assert result.detail['blocked_send']['content'][1]['text'] is None
    assert entry.detail['blocked_send']['content'][0]['text'] is None


def test_digest_preserves_note_and_adds_filename_once(ctx):
    _, file, send, _ = setup_file_send(ctx)
    send.status = 'deferred'
    ctx.store.sends.put(send)
    item = DigestItem(snd_id=send.id, topic='项目', text='等你审阅', from_node='core', created_at=ctx.now())
    ctx.store.digest.put(item)
    response = digest(ctx)
    assert response.items[0].text == '等你审阅\n附件：' + file.name
    assert response.text.count(file.name) == 1
    assert ctx.store.digest.require(send.id).text == '等你审阅'
    item.text += '\n附件：' + file.name
    ctx.store.digest.put(item)
    assert digest(ctx).items[0].text.count(file.name) == 1
