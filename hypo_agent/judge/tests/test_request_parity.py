"""核对生产 B2/B3 发出的 HTTP 请求。"""
from datetime import timedelta
import json

import httpx
import pytest

from hypo_agent.judge.actions import ACTION_IDS
from hypo_agent.judge.decisions import build_request
from hypo_agent.judge.inputs import B2
from hypo_agent.schema import (Batch, Content, Event, FileRef, GroupMemberRole, Label, Place, PlaceCard,
    PlaceProfile, PersonProfile, Rule, Sender)
from hypo_agent.switchboard import tagging
from .probabilities import answer
from .test_background import T, H, objects


@pytest.mark.parametrize('kind,bound,known,merge,actions,backfill,owner_only,assistant_view,same_name', [
    ('group', True, True, True, True, False, False, False, False),
    ('group', False, False, True, True, True, False, False, False),
    ('direct', False, False, False, False, False, False, False, False),
    ('group', False, True, True, True, False, True, False, False),
    ('direct', False, False, True, True, False, True, True, False),
    ('group', False, False, True, True, False, False, False, True),
])
@pytest.mark.asyncio
async def test_http_body_contract(ctx, monkeypatch, kind, bound, known, merge, actions, backfill, owner_only, assistant_view, same_name):
    evaluated = T + (timedelta(days=2) if backfill else timedelta(seconds=1))
    monkeypatch.setattr(ctx, 'now', lambda: evaluated)
    cfg = ctx.config.current
    j = cfg.judges
    j.implementation, j.endpoint, j.model = 'decisions', 'https://mock.invalid/v1/decisions', 'fixture-model'
    j.api_key_env = 'TEST_REQUEST_PARITY'
    j.action_judging, j.merge_owner_node, j.apply_question_rules = actions, merge, owner_only
    j.include_place_metadata = j.include_speaker_identity = j.include_attachment_metadata = j.include_message_times = True
    j.context_fields = ['place', 'speaker', 'history', 'mentions']
    j.owner_context = '不应注入的全局近况'
    monkeypatch.setenv(j.api_key_env, 'fixture-only')
    store = ctx.store
    ch = 'sim_qq'
    place = Place(id='parity-room', title='纸艺讨论', kind=kind)
    key = ch + ':' + place.id
    peer = store.persons.require('ps_00000000000000000000000002')
    peer.profile = PersonProfile(role='讲师', relationship='同校', is_teacher=True, interaction_points=['纸艺课'], known_since=T-2*H)
    store.persons.put(peer)
    participant = next(a.account for a in peer.accounts if a.channel_id == ch)
    profile = PlaceProfile(purpose='纸艺交流', owner_role='成员', member_count=7, key_members=[
        GroupMemberRole(person_id=peer.id, role='讲师', known_since=T-2*H)], known_since=T-2*H) if known else None
    store.places.put(PlaceCard(place_key=key, title=place.title, kind=place.kind, profile=profile))
    store.rules.put(Rule(info_class='public', min_level=0, scope='global'))
    store.objects.put(objects('obj_parity', '本场准备展览', person=None, place=key, observed=T-H-timedelta(minutes=1), expiry=T+H))
    if bound:
        node = next(n for n in store.nodes.list() if n.kind == 'manager')
        node.places.append(key)
        store.nodes.put(node)
    store.files.put(FileRef(id='fil_parity', path='private/storage/path.pdf', name='纸艺讲义.pdf', mime='application/pdf',
                            size=3, labels=[Label(info_class='unclassified')], origin='evt_parity2'))

    def event(id_, when, account, name, parts, batch_id='bat_parity', *, mentions_owner=False, disposition='accepted'):
        return store.events.put(Event(id=id_, occurred_at=when, received_at=evaluated, channel_id=ch, bat_id=batch_id,
            kind='message', dedup_key=id_, place=place, sender=Sender(account=account, display_name=name),
            seen_from='assistant' if assistant_view else 'owner', mentions_owner=mentions_owner, content=parts, disposition=disposition))

    old = event('evt_parity0', T-H, participant, '其他显示名', [Content(type='text', text='前文消息')], 'bat_earlier')
    ignored = event('evt_parity_ignored', T-H, participant, '其他显示名',
                    [Content(type='text', text='忽略的不进前文')], 'bat_earlier', disposition='ignored')
    same_batch = event('evt_parity_same', T-H, participant, '其他显示名',
                       [Content(type='text', text='同批的不进前文')])
    first = event('evt_parity1', T-timedelta(minutes=2), 'owner-qq', '作者', [Content(type='text', text='准备做手册')])
    card = '<msg><appmsg><title>纸艺资料</title><url>https://never-printed.invalid</url></appmsg></msg>'
    acct, name = ('owner-qq', '作者') if owner_only else (participant, '其他显示名')
    if same_name:
        acct, name = 'unregistered-qq', peer.name
    last = event('evt_parity2', T, acct, name, [Content(type='text', text=card), Content(type='image'),
                Content(type='file', file_id='fil_parity')], mentions_owner=not owner_only)
    future = event('evt_parity3', T+H, participant, '其他显示名', [Content(type='text', text='未来消息')], 'bat_future')
    batch = Batch(id='bat_parity', place_key=key, event_ids=[first.id, last.id], opened_at=evaluated,
                  closed_at=evaluated, close_reason='single', status='closed', config_version=ctx.config.version)
    production = []

    def handler(req):
        assert req.headers['content-type'] == 'application/json'
        production.append(req.content)
        body = json.loads(req.content)
        answers = [answer(q['name'], choices := [choice['value'] for choice in q['choices']], choices[0], .95)
                   for q in body['questions']]
        return httpx.Response(200, json={'model': j.model, 'answers': answers})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        ctx.judge.decisions.http = http
        tagging.recognize(ctx, batch, [first, last])
        assert await tagging.matter(ctx, batch, [first, last], cfg)
        await tagging.ownership(ctx, batch, [first, last], cfg)
    assert len(production) == (1 if merge or bound else 2)
    payload = json.loads(production[0])
    expected_b2 = ('matter',) if owner_only and not assistant_view else B2
    ids = [q['name'] for q in payload['questions']]
    assert ids == [*expected_b2, *(ACTION_IDS if actions else ()), *(['owner_node'] if merge and not bound and not assistant_view else [])]
    inputs = json.loads(payload['input'])
    assert all(value not in payload['input'] for value in ('未来消息', '忽略的不进前文', '同批的不进前文', 'never-printed', 'owner-qq', '不应注入', 'private/storage'))
    assert inputs['last_message_at'] != inputs['evaluated_at'] and '前文消息' in inputs['history']
    assert '纸艺资料' in inputs['text'] and '准备做手册' in inputs['text']
    assert inputs['attachments'] == '[图片：附件内容未知]\n[文件：纸艺讲义.pdf]'
    assert inputs['owner_role_in_place'] == ('成员' if known else '未登记')
    if kind == 'group':
        assert inputs['group_size'] == (7 if known else '未知')
        assert inputs['group_members'] == (f'{peer.name}（讲师）' if known else '未知')
    else:
        assert 'group_members' not in inputs
    if not owner_only and not same_name:
        assert '往来要点：纸艺课' in inputs['speaker_identities']
        assert '优先级：teacher' in inputs['speaker_identities']
    if same_name:
        assert f'{peer.name}：未登记' in inputs['speaker_identities']


def test_build_request_normalizes_field_and_question_order(ctx):
    cfg = ctx.config.current.judges
    left = build_request(('urgent', 'matter', 'urgent'), {'text': '说明', 'x': '额外', 'place': '会话', '_trace_id': 'A'}, cfg)
    right = build_request(('matter', 'urgent'), {'x': '额外', 'place': '会话', 'text': '说明', '_trace_id': 'B'}, cfg)
    assert left == right
    assert [x['name'] for x in left[0]] == ['matter', 'urgent']
