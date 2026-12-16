from datetime import timedelta
from hypo_agent.console.facets import facets
from hypo_agent.console.queries import traces
from hypo_agent.schema import *


def member_batch(ctx, *, recorded=True):
    key, title = 'sim_qq:member-review', '项目讨论群'
    ctx.store.places.put(PlaceCard(place_key=key, title=title, kind='group', audience_level=0))
    batch = Batch(id=new_id('bat'), place_key=key, event_ids=[], opened_at=ctx.now(), status='done')
    event = Event(id=new_id('evt'), kind='member_joined', bat_id=batch.id, dedup_key=new_id('evt'),
        channel_id='sim_qq', occurred_at=ctx.now(), received_at=ctx.now(),
        place=Place(id='member-review', title='渠道旧群名', kind='group'),
        sender=Sender(account='new-member-account', display_name='新人昵称'), content=[])
    batch.event_ids.append(event.id)
    ctx.store.events.put(event)
    ctx.store.batches.put(batch)
    if recorded:
        ctx.log(batch.id, 'A3', 'accept', title + '有新成员加入，可见等级降为公开', evt_id=event.id)
    return batch, event, title


def test_member_joined_lists_group_and_a3_human_record(ctx):
    batch, event, title = member_batch(ctx)
    item = traces(ctx, category='internal').items[0]
    assert item.first_text == title + '有新成员加入，可见等级降为公开'
    assert item.summary == item.first_text + '；只记录'
    assert item.person_names == [] and item.place_name == title
    assert item.category_name == '系统内部'
    assert any(option.id == 'internal' and option.name == item.category_name for option in facets(ctx).categories)
    assert ctx.store.events.require(event.id).sender.account == 'new-member-account'
    assert item.batch.id == batch.id


def test_member_joined_fallback_and_open_confirmation(ctx):
    batch, _, title = member_batch(ctx, recorded=False)
    ctx.store.asks.put(Ask(id=new_id('ask'), code=28, trace_id=batch.id, from_node='core',
        question='确认群的可见等级吗？', context=AskContext(who='你', where=title, quote='', guess='群成员变化'),
        options=['同意', '拒绝'], urgency='now', expires_at=ctx.now() + timedelta(days=1)))
    item = traces(ctx).items[0]
    assert item.first_text == title + '有新成员加入，可见等级降为公开'
    assert item.result == 'waiting_ask' and item.has_open_asks
    assert item.person_names == [] and item.place_name == title


def test_member_joined_is_detected_from_kind_not_payload_type(ctx):
    batch = Batch(id=new_id('bat'), place_key='internal', event_ids=[], opened_at=ctx.now(), status='done')
    event = Event(id=new_id('evt'), kind='system', bat_id=batch.id, dedup_key=new_id('evt'),
        occurred_at=ctx.now(), received_at=ctx.now(), payload={'type': 'member_joined'})
    batch.event_ids.append(event.id)
    ctx.store.events.put(event)
    ctx.store.batches.put(batch)
    item = traces(ctx).items[0]
    assert item.category_name == '系统内部'
    assert '新成员加入' not in item.first_text
