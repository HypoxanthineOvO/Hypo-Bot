from datetime import timedelta

from hypo_agent.schema import Content, Event, PersonProfile, Place, Sender, SendRequest, new_id
from hypo_agent.switchboard.mentions import mentions_owner
from hypo_agent.switchboard.state import initial_tags


def test_notice_speaker_uses_registered_name_and_hides_raw_accounts(ctx):
    stamp = ctx.now()
    event = Event(id=new_id('evt'), dedup_key='sim_qq:notice', bat_id=new_id('bat'), kind='message',
                  channel_id='sim_qq', received_at=stamp, occurred_at=stamp,
                  sender=Sender(account='owner-qq', display_name='unknown'))
    assert ctx.switchboard.speaker_display(event) == ctx.owner().name
    event.sender = Sender(account='peer-id', display_name='peer-id')
    assert ctx.switchboard.speaker_display(event) == ''


def test_mentions_owner_flags_names_and_negatives(ctx):
    owner = ctx.owner()
    owner.profile = PersonProfile(aliases=['纸艺师', 'Ink'])
    ctx.store.persons.put(owner)
    stamp = ctx.now()

    def message(text='', **kwargs):
        return Event.model_validate({'id':'evt_mention','dedup_key':'sim_qq:msg','bat_id':'b', 'kind':'message',
            'channel_id':'sim_qq', 'received_at':stamp,'occurred_at':stamp,
            'place':Place(id='room', title='测试群',kind='group'), 'sender':Sender(account='other',display_name='某人'),
            'content':[Content(type='text',text=text)], **kwargs})

    assert mentions_owner(message(mentions_owner=True), ctx)
    for text in (f'{owner.name}请看看', '请纸艺师看', '找ＩＮＫ！'):
        assert mentions_owner(message(text), ctx)
    for text in ('用 link', 'https://example.com/ink', 'a.ink@example.com', '只是聊天'):
        assert not mentions_owner(message(text), ctx)
    assert not mentions_owner(message('纸艺师', seen_from='owner', from_self=True, mentions_owner=True), ctx)
    assert not mentions_owner(message('纸艺师', sender=Sender(account='owner-qq',display_name='本人')), ctx)
    assert mentions_owner(message('纸艺师', seen_from='assistant', from_self=True), ctx)
    assert not mentions_owner(message(kind='timer', mentions_owner=True), ctx)
    target = message('原消息', id='evt_prior', dedup_key='sim_qq:message_0.db:Msg_t:1',
        sender=Sender(account='owner-qq',display_name='本人'), occurred_at=stamp - timedelta(seconds=1))
    ctx.store.events.put(target)
    for ref in (target.id, target.dedup_key, 'message_0.db:Msg_t:1'):
        assert mentions_owner(message('回复', reply_to=ref), ctx)
        assert not mentions_owner(message('回复', reply_to=ref,
            place=Place(id='different',title='别的群',kind='group')), ctx)
    assert not mentions_owner(message('回复', reply_to='不存在'), ctx)


def test_initial_tags_sets_to_assistant_when_group_reply_targets_assistant(ctx):
    stamp = ctx.now()
    room = Place(id='room-1', title='项目群', kind='group')
    other_room = Place(id='room-2', title='别的群', kind='group')
    assistant_send = SendRequest.model_validate({
        'id': new_id('snd'),
        'trace_id': new_id('bat'),
        'dlv_id': new_id('dlv'),
        'from_node': ctx.nodes.director().id,
        'kind': 'say',
        'target': {'place': 'sim_qq:room-1'},
        'content': [{'type': 'text', 'text': '已查清，是否改？'}],
        'content_hash': 'hash-srv-assist-1',
        'status': 'sent',
        'channel_message_id': 'srv-assist-1',
    })
    ctx.store.sends.put(assistant_send)
    peer_msg = Event.model_validate({
        'id': new_id('evt'), 'dedup_key': 'sim_qq:peer-1', 'bat_id': new_id('bat'), 'kind': 'message',
        'channel_id': 'sim_qq', 'seen_from': 'assistant', 'from_self': False,
        'received_at': stamp, 'occurred_at': stamp,
        'place': room, 'sender': Sender(account='peer-a', display_name='同学A'),
        'content': [Content(type='text', text='群友发言')],
    })
    ctx.store.events.put(peer_msg)

    def reply(ref, *, place=room, sender_account='owner-qq', from_self=False):
        return Event.model_validate({
            'id': new_id('evt'), 'dedup_key': new_id('evt'), 'bat_id': new_id('bat'), 'kind': 'message',
            'channel_id': 'sim_qq', 'seen_from': 'assistant', 'from_self': from_self,
            'received_at': stamp, 'occurred_at': stamp,
            'place': place, 'sender': Sender(account=sender_account, display_name='说话人'),
            'reply_to': ref, 'content': [Content(type='text', text='改吧')],
        })

    assert initial_tags(ctx, reply('srv-assist-1')).to_assistant is True
    assert initial_tags(ctx, reply(peer_msg.id)).to_assistant is False
    assert initial_tags(ctx, reply('srv-assist-1', place=other_room)).to_assistant is False
    assert initial_tags(ctx, reply('srv-assist-1', sender_account='qq', from_self=True)).to_assistant is False
