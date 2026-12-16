from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from hypo_agent.archive.policy import quote_labels, save_quote
from hypo_agent.archive.tests.test_corrections import message
from hypo_agent.schema import (AgentError, Content, Delivery, FileRef, Label, NodeCard, ObjectCard,
    PlaceCard, Quote, Rule, ToolInvocation, new_id)
from hypo_agent.schema.base import READONLY_PRIVATE


async def invoke(ctx, delivery, name, args):
    return await ctx.tools.invoke(delivery.node_id, ToolInvocation(dlv_id=delivery.id,
        tool_call_id=new_id('tsk'), name=name, arguments=args))


def new_delivery(ctx, kind, places=()):
    node = NodeCard(id=new_id('nd'), name='另一个会话', kind=kind, scope='测试', places=list(places))
    ctx.store.nodes.put(node)
    delivery = Delivery(id=new_id('dlv'), trace_id=new_id('bat'), node_id=node.id, events=[],
        expect='reply', reply_place=next(iter(places), None), status='submitted')
    ctx.store.deliveries.put(delivery)
    return delivery


@pytest.mark.parametrize('restricted', ['never_test', READONLY_PRIVATE])
@pytest.mark.parametrize('origin', ['delivery', 'session', 'event'])
async def test_history_keeps_labels_and_other_session_cannot_send(
        ctx, active_delivery, adapter_mock, monkeypatch, restricted, origin):
    writer, delivery = active_delivery
    high = Label(info_class=restricted, node_id=writer.id)
    low = Label(info_class='public_test')
    ctx.store.rules.put(Rule(info_class=low.info_class, min_level=0, scope='global'))
    # Even a permissive store rule cannot relax readonly_private.
    ctx.store.rules.put(Rule(info_class=restricted, min_level=0, scope='global', never=restricted == 'never_test'))
    ref = 'evt_legacy'
    if origin == 'delivery':
        ctx.store.append_delivery_labels(delivery.id, [high])
    elif origin == 'session':
        writer.seen_labels = [high]
        ctx.store.nodes.put(writer)
    else:
        file = FileRef(id=new_id('fil'), name='test', path='test', mime='text/plain', size=0,
                       labels=[high], origin='test')
        ctx.store.files.put(file)
        event = message(ctx, 'console', 'console-owner', 'owner', '合成档案', ctx.now(),
                        attachments=[Content(type='file', file_id=file.id)])
        delivery.events = [event]
        ctx.store.deliveries.put(delivery)
        # Source-event labels come from the server, not from the caller's reported source.
        assert not ctx.store.get_delivery_labels(delivery.id)
    card = ObjectCard(id=new_id('obj'), type='project', title='合成档案标签测试', body='旧正文',
        labels=[low], source_refs=[ref], version=1, updated_at=ctx.now())
    ctx.store.objects.put(card)
    result = await invoke(ctx, delivery, 'archive.write', {'kind': 'object', 'source_refs': [ref],
        'data': {'id': card.id, 'body': '新正文', 'labels': []}})
    assert result['version'] == 2
    assert ctx.store.objects.history(card.id) == [card]
    assert high in ctx.store.objects.require(card.id).labels

    reader = new_delivery(ctx, 'manager')
    # A low-labeled session cannot lower the persisted classification by editing it again.
    await invoke(ctx, reader, 'archive.write', {'kind': 'object', 'source_refs': [ref],
        'data': {'id': card.id, 'labels': [low.model_dump()]}})
    recalled = (await invoke(ctx, reader, 'archive.search', {'query': card.title}))['items']
    assert [item['id'] for item in recalled] == [card.id]
    assert high.model_dump() in recalled[0]['labels']
    assert high in ctx.store.get_delivery_labels(reader.id)
    ctx.config.current.gate.ask_before_send = False
    outbound = AsyncMock(wraps=ctx.outbound.send)
    monkeypatch.setattr(ctx.outbound, 'send', outbound)
    result = await invoke(ctx, reader, 'outbox.send', {'target': {'place': 'test:other'},
        'content': [{'type': 'text', 'text': '合成防护回归'}]})
    assert result['status'] == 'blocked'
    assert high in ctx.store.sends.require(result['snd_id']).verdict.failed_labels
    # The blocked content never leaves the agent. Only its notice reaches the owner's console.
    outbound.assert_awaited_once()
    notice, = outbound.await_args.args
    assert notice.id == 'snd_gate_block_' + result['snd_id']
    assert ctx.store.get_send_route(notice.id) == 'console:owner'
    assert not adapter_mock.requests

    place = PlaceCard(place_key='test:peer', title='测试', kind='group', audience_level=4)
    ctx.store.places.put(place)
    chat = new_delivery(ctx, 'chat', [place.place_key])
    with pytest.raises(AgentError, match='可见等级'):
        await invoke(ctx, chat, 'archive.read', {'id': card.id})


async def test_quote_and_correction_keep_restrictions_from_earlier_source(ctx, active_delivery):
    node, delivery = active_delivery
    high = Label(info_class=READONLY_PRIVATE, node_id=node.id)
    event = message(ctx, 'console', 'console-owner', 'owner', '更正后的文字', ctx.now())
    old = Quote(id=new_id('qt'), speaker=ctx.owner().id, text='旧原话', event_id='evt_old',
                at=ctx.now() - timedelta(hours=1))
    save_quote(ctx, old, [high], None)
    delivery.events = [event]
    ctx.store.deliveries.put(delivery)
    corrected = await invoke(ctx, delivery, 'archive.write', {'kind': 'correction',
        'source_refs': [event.id], 'data': {'supersedes': old.id}})
    assert high in quote_labels(ctx, corrected['id'])
    quote = await invoke(ctx, delivery, 'archive.write', {'kind': 'quote', 'source_refs': [corrected['id']],
        'data': {'speaker': ctx.owner().id, 'text': '引用更正', 'event_id': event.id, 'labels': []}})
    assert high in quote_labels(ctx, quote['id'])
    assert ctx.store.quotes.require(old.id) == old
    fresh = new_delivery(ctx, 'manager')
    assert high.model_dump() in (await invoke(ctx, fresh, 'archive.read', {'id': quote['id']}))['item']['labels']
    with pytest.raises(AgentError, match='不能保存受限'):
        await invoke(ctx, delivery, 'archive.write', {'kind': 'guide', 'source_refs': [quote['id']], 'data': {}})
