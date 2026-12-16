from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
import yaml
from pydantic import ValidationError

from hypo_agent.judge.background import read_batch_background
from hypo_agent.judge.inputs import MessageContext
from hypo_agent.schema import (AgentError, ArchiveWriteArgs, GroupMemberRole, JudgeContextFact,
    Label, ObjectCard, Person, PersonProfile, PlaceCard, PlaceProfile, Rule)
from hypo_agent.seed.service import SeedService
from hypo_agent.shared.temporal import assess


T = datetime(2026, 11, 18, 8, tzinfo=timezone.utc)
H = timedelta(hours=1)


def objects(identifier, text, *, person='p_friend', place=None, observed=T-H, expiry=T+H, labels=('public',)):
    return ObjectCard(id=identifier, type='context', title='不外发的标题', body='敏感档案正文', source_refs=['evt_source'],
        labels=[Label(info_class=x) for x in labels], version=1, updated_at=T,
        judge_context=JudgeContextFact(summary=text, person_ids=[person] if person else [],
            place_keys=[place] if place else [], observed_at=observed, expires_at=expiry))


def test_shared_reader_uses_only_scoped_dated_public_summaries(ctx):
    store = ctx.store
    store.rules.put(Rule(info_class='public', min_level=0, scope='global'))
    store.persons.put(Person(id='p_friend', name='阿林', profile=PersonProfile(relationship='同校', role='老师',
        is_teacher=True, interaction_points=['讨论纸艺', '电话 13912345678', 'owner-qq'])) )
    store.places.put(PlaceCard(place_key='chat:test', title='群', kind='group', profile=PlaceProfile(
        purpose='纸艺交流', owner_role='成员', member_count=4, key_members=[GroupMemberRole(person_id='p_friend', role='讲师'),
                GroupMemberRole(person_id='p_future', known_since=T+H)])))
    store.persons.put(Person(id='p_future', name='后来加入的人'))
    for card in [objects('ok', '近期准备纸艺项目'), objects('future', '尚未发生', observed=T, expiry=T+H),
                 objects('expired', '已过期', observed=T-H, expiry=T), objects('outside', '无关人物', person='p_future'),
                 objects('unlabelled', '未公开', labels=()), objects('private', '受限资料', labels=('missing-rule',)),
                 objects('place', '本群近期布展', person=None, place='chat:test')]:
        store.objects.put(card)
    result = read_batch_background(store, (MessageContext('纸艺', person_id='p_friend'),), 'chat:test', 'group', T, T)
    assert result.speakers['p_friend'].is_teacher is True
    assert result.speakers['p_friend'].interaction_points == ('讨论纸艺', '电话 [手机号]', '[账号]')
    assert result.speakers['p_friend'].current_facts == ('近期准备纸艺项目',)
    assert result.place_facts == ('本群近期布展',)
    assert result.key_members == (('阿林', '讲师'),) and result.member_count == 4
    assert read_batch_background(store, (), 'elsewhere', 'group', T, T).speakers == {}
    assert read_batch_background(store, (), 'elsewhere', 'group', T, T).place_facts == ()


def test_scoped_object_snapshots_are_dated_and_suppress_expired_and_replaced_facts(ctx):
    store = ctx.store
    store.rules.put(Rule(info_class="public", min_level=0, scope="global"))
    for card, changes in (
        (objects("fresh", "正在准备展览", place="chat:test"), {"temporal_kind": "ephemeral_state"}),
        (objects("expired-meta", "已过期的对象", place="chat:test"), {"expires_at": T}),
        (objects("replaced", "已替换的对象", place="chat:test"), {"superseded_by": "fresh"}),
    ):
        store.objects.put(card.model_copy(update=changes))
    messages = (MessageContext("进展", person_id="p_friend"),)
    background = read_batch_background(store, messages, "chat:test", "group", T, T)
    assert background.place_facts == ("状态快照（2026年11月18日）：正在准备展览",)
    assert background.speakers["p_friend"].current_facts == background.place_facts
    assert not read_batch_background(store, messages, "chat:test", "group", T, T,
                                     freshness_at=T + H).place_facts


@pytest.mark.parametrize(("zone", "day"), [("Asia/Shanghai", 6), ("UTC", 5)])
def test_background_dates_use_display_timezone_without_rewriting_observed_at(ctx, zone, day):
    store = ctx.store
    store.rules.put(Rule(info_class="public", min_level=0, scope="global"))
    observed = datetime(2026, 12, 5, 16, 12, tzinfo=timezone.utc)
    at = observed + H
    card = objects("timezone-snapshot", "正在定位故障", place="chat:test", observed=observed, expiry=at + H)
    card.temporal_kind, card.as_of = "ephemeral_state", observed
    store.objects.put(card)
    background = read_batch_background(store, (), "chat:test", "group", at, at, zone=ZoneInfo(zone))
    assert background.place_facts == (f"状态快照（2026年12月{day}日）：正在定位故障",)
    assert assess(card, at.astimezone(ZoneInfo(zone)))["as_of"].isoformat() == observed.isoformat()


@pytest.mark.parametrize('profile_since', [None, T, T+H])
def test_historical_reader_hides_undated_and_future_fields(ctx, profile_since):
    store = ctx.store
    store.persons.put(Person(id='past', name='往日同学'))
    store.persons.put(Person(id='future', name='未知的人', profile=PersonProfile(
        role='新登记角色', interaction_points=['新登记往来'], known_since=profile_since)))
    store.places.put(PlaceCard(place_key='chat:test', title='群', kind='group', profile=PlaceProfile(
        purpose='新登记群用途', member_count=99, known_since=profile_since,
        key_members=[GroupMemberRole(person_id='past', known_since=T-H),
                     GroupMemberRole(person_id='future', known_since=profile_since)])))
    result = read_batch_background(store, (MessageContext('纸艺', person_id='future'),), 'chat:test', 'group', T, T,
                                   as_of=True, fallback_role='当前角色')
    assert result.speakers == {} and not result.purpose and not result.owner_role and result.member_count is None
    assert result.key_members == (('往日同学', ''),)


def test_seed_diff_apply_exports_typed_context(ctx, tmp_path):
    person = Person(id='p_friend', name='阿林', profile=PersonProfile(is_teacher=True))
    place = PlaceCard(place_key='chat:test', title='群', kind='group', profile=PlaceProfile(
        key_members=[GroupMemberRole(person_id=person.id, role='组员')]))
    fact = objects('obj_shared', '近期准备纸艺项目')
    seed = {'persons': [person], 'places': [place], 'objects': [fact]}
    path = tmp_path / 'seed.yaml'
    path.write_text(yaml.safe_dump({key: [item.model_dump(mode='json') for item in value] for key, value in seed.items()}))
    importer = SeedService(ctx.store)
    assert len(importer.diff(tmp_path).added) == 3
    assert len(importer.apply(tmp_path).added) == 3
    assert not importer.diff(tmp_path).conflicts
    assert ctx.store.persons.require(person.id).profile.is_teacher is True
    assert ctx.store.objects.require(fact.id).judge_context == fact.judge_context
    assert ctx.store.places.require(place.place_key).profile == place.profile


@pytest.mark.asyncio
async def test_archive_context_projection_is_director_only(ctx):
    nodes = ctx.store.nodes.list()
    director = next(n for n in nodes if n.kind == 'director')
    manager = next(n for n in nodes if n.kind == 'manager')
    person = ctx.store.persons.list()[0]
    fact = objects('obj_public_summary', '准备布展', person=person.id)
    args = ArchiveWriteArgs(kind='object', source_refs=fact.source_refs,
        data=fact.model_dump(mode='json', exclude={'version', 'updated_at', 'source_refs'}))
    with pytest.raises(AgentError, match='仅主任'):
        await ctx.archive.write(args, manager.id, 'test')
    await ctx.archive.write(args, director.id, 'test')
    assert ctx.store.objects.require(fact.id).judge_context.summary == '准备布展'
    with pytest.raises(AgentError, match='仅主任'):
        await ctx.archive.write(ArchiveWriteArgs(kind='object', source_refs=fact.source_refs,
            data={'id': fact.id, 'labels': []}), manager.id, 'test')


def test_context_constraints_reject_unscoped_undated_or_oversized():
    with pytest.raises(ValidationError, match='须关联'):
        JudgeContextFact(summary='近期准备纸艺项目', observed_at=T, expires_at=T+H)
    with pytest.raises(ValidationError, match='有效期'):
        JudgeContextFact(summary='近期准备纸艺项目', observed_at=T, expires_at=T, person_ids=['p_friend'])
    with pytest.raises(ValidationError):
        PersonProfile(interaction_points=['x'*2001])
    assert PersonProfile(interaction_points=['x'*600]).interaction_points == ['x'*600]
