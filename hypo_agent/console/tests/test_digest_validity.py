from datetime import timedelta
import pytest
from hypo_agent.console.actions import digest
from hypo_agent.schema import *


def digest_item(ctx, status='deferred', *, snd_id=None, sent_at=None, text='今晚处理这条记录'):
    request = SendRequest(id=snd_id or new_id('snd'), trace_id=new_id('bat'), from_node='core',
        kind='notify_owner', target=OwnerTarget(owner_tier='nightly', topic='待办'),
        content=[SendContent(type='text', text=text)], content_hash='测试摘要', status=status)
    item = DigestItem(snd_id=request.id, topic='待办', text=text, from_node='core',
                      created_at=ctx.now(), sent_at=sent_at)
    ctx.store.sends.put(request)
    ctx.store.digest.put(item)
    return request, item


@pytest.mark.parametrize('status', ['blocked', 'sent', 'approved', 'waiting_ask', 'failed',
                                   'unknown', 'dry_run', 'received', 'relayed', 'sending'])
def test_digest_ignores_stale_items_when_request_left_deferred(ctx, status):
    request, item = digest_item(ctx, status)
    result = digest(ctx)
    assert result.items == [] and result.text == ''
    assert ctx.store.digest.require(item.snd_id).sent_at is None
    assert ctx.store.sends.require(request.id).status == status


def test_digest_ignores_sent_and_orphaned_items_but_keeps_valid_item_once(ctx):
    valid, _ = digest_item(ctx)
    digest_item(ctx, sent_at=ctx.now())
    ctx.store.digest.put(DigestItem(snd_id=new_id('snd'), topic='旧项', text='找不到申请',
                                   from_node='core', created_at=ctx.now()))
    result = digest(ctx)
    assert [item.snd_id for item in result.items] == [valid.id]
    assert result.items[0].trace_id == valid.trace_id
    assert result.text.count('今晚处理这条记录') == 1


def test_digest_only_reads_unexpired_pending_send_references(ctx, monkeypatch):
    request, _ = digest_item(ctx)
    digest_item(ctx, sent_at=ctx.now())
    ctx.store.sends.put(request.model_copy(update={'id': new_id('snd')}))
    decoded = []
    validate = SendRequest.model_validate_json

    def read_send(data):
        send = validate(data)
        decoded.append(send.id)
        return send

    monkeypatch.setattr(SendRequest, 'model_validate_json', read_send)
    assert [item.snd_id for item in digest(ctx).items] == [request.id]
    assert decoded == [request.id]


def test_nightly_asks_appear_once_and_terminal_notices_never_linger(ctx):
    expected = None
    for code, status in enumerate(('open', 'answered', 'expired'), start=1):
        question = f'请示问题{code}'
        ask = Ask(id=new_id('ask'), code=code, trace_id='system', from_node='core',
            question=question, context=AskContext(who='你', where='控制台', quote='请确认', guess='需要答复'),
            options=['同意', '拒绝'], urgency='nightly', status=status,
            expires_at=ctx.now() + timedelta(days=1))
        ctx.store.asks.put(ask)
        digest_item(ctx, snd_id='snd_notice_' + ask.id, text=question)
        if status == 'open':
            expected = ask.id
    result = digest(ctx)
    assert result.items == []
    assert [ask.id for ask in result.asks] == [expected]
    assert result.text.count('请示问题') == 1
    assert '请示问题2' not in result.text and '请示问题3' not in result.text
