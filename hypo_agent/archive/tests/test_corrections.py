from datetime import timedelta

import pytest

from hypo_agent.schema import (AgentError, ArchiveSearchArgs, Content, Event, Place, Quote, Sender, ToolInvocation, new_id)


def message(ctx, channel, account, place, text, at, *, attachments=()):
    event = Event(id=new_id('evt'), kind='message', dedup_key=new_id('evt'),
        occurred_at=at, received_at=ctx.now(), bat_id=new_id('bat'), channel_id=channel,
        place=Place(id=place, kind='direct', title='合成测试'),
        sender=Sender(account=account, display_name='合成测试'), content=[Content(type='text', text=text), *attachments])
    ctx.store.events.put(event)
    return event


@pytest.mark.asyncio
async def test_owner_correction_keeps_original_and_replaces_it_in_recall(ctx, active_delivery):
    node, delivery = active_delivery
    at = ctx.now()
    old = Quote(id=new_id('qt'), speaker=ctx.owner().id, text='GPU 选择早上的测试窗口。',
        event_id='evt_legacy', at=at - timedelta(hours=1), attached_to=[node.id])
    ctx.store.quotes.put(old)
    event = message(ctx, 'console', 'console-owner', 'owner', '  GPU 改到晚上测试。  ', at)
    next_event = message(ctx, 'console', 'console-owner', 'owner', 'GPU 改到下周测试。', at + timedelta(minutes=1))
    outsider = message(ctx, 'test', 'console-owner', 'owner', 'GPU 擅自改到清晨。', at)
    delivery.events = [event, next_event, outsider]
    ctx.store.deliveries.put(delivery)

    async def call(key, name, args):
        return await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id=key,
            name=name, arguments=args))

    async def correct(source, target, key):
        return await call(key, 'archive.write', {'kind': 'correction', 'data': {'supersedes': target},
                                                'source_refs': [source.id]})

    with pytest.raises(AgentError, match='只有已登记的本人消息'):
        await correct(outsider, old.id, 'outside')
    unrelated = message(ctx, 'console', 'console-owner', 'owner', 'GPU 不在本次派送。', at)
    with pytest.raises(AgentError, match='本次派送'):
        await correct(unrelated, old.id, 'unrelated')
    updated = await correct(event, old.id, 'correct')
    assert await correct(event, old.id, 'correct') == updated
    assert ctx.store.quotes.require(old.id) == old
    assert ctx.store.quotes.require(updated['id']).text == '  GPU 改到晚上测试。  '
    original = (await call('read-original', 'archive.read', {'id': old.id}))['item']
    assert original['status'] == 'superseded' and original['superseded_by'] == updated['id']
    assert original['source_refs'] == [old.event_id]
    first = (await call('search-first', 'archive.search', {'query': 'GPU', 'limit': 1}))['items'][0]
    assert first['id'] == updated['id'] and first['supersedes'] == old.id
    assert first['source_refs'] == [event.id] and first['labels'] == original['labels']
    with pytest.raises(AgentError, match='这条原话已被覆盖'):
        await correct(next_event, old.id, 'stale')
    with pytest.raises(AgentError, match='必须晚于'):
        await correct(event, updated['id'], 'old-event')
    newest = await correct(next_event, updated['id'], 'latest')
    latest = (await call('search-latest', 'archive.search', {'query': 'GPU', 'kinds': ['quote']}))['items']
    assert [item['id'] for item in latest] == [newest['id']]
    history = (await call('search-history', 'archive.search',
        {'query': 'GPU', 'kinds': ['quote'], 'include_stale': True}))['items']
    assert [item['id'] for item in history] == [newest['id'], old.id, updated['id']]
    assert [item['freshness']['stale'] for item in history] == [False, True, True]


@pytest.mark.parametrize("with_expiry", [False, True])
async def test_snapshot_correction_uses_its_own_observation_and_keeps_state_lifecycle(ctx, active_delivery, with_expiry):
    node, delivery = active_delivery
    now = ctx.now()
    original = Quote(id=new_id("qt"), speaker=ctx.owner().id, text="主机状态：离线", event_id="evt_old",
        at=now - timedelta(days=40), temporal_kind="ephemeral_state",
        expires_at=now + timedelta(days=1) if with_expiry else None)
    ctx.store.quotes.put(original)
    event = message(ctx, "console", "console-owner", "owner", "主机状态：测试恢复", now - timedelta(days=2))
    delivery.events = [event]
    ctx.store.deliveries.put(delivery)
    corrected = await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="correction-lifecycle",
        name="archive.write", arguments={"kind": "correction", "data": {"supersedes": original.id},
                                         "source_refs": [event.id]}))
    quote = ctx.store.quotes.require(corrected["id"])
    assert quote.temporal_kind == original.temporal_kind and quote.as_of == event.occurred_at
    assert quote.expires_at == original.expires_at

    assert [item.id for item in (await ctx.archive.search(ArchiveSearchArgs(query="主机状态"), node.id)).items] == [quote.id]
    ctx.clock_offset_s += (2 if with_expiry else 29) * 24 * 3600
    assert not (await ctx.archive.search(ArchiveSearchArgs(query="主机状态"), node.id)).items
    history = await ctx.archive.search(ArchiveSearchArgs(query="主机状态", include_stale=True), node.id)
    assert {item.id: item.freshness.reason for item in history.items} == {
        original.id: "superseded", quote.id: "expired" if with_expiry else "aged"}
