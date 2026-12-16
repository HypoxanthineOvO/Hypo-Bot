from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from hypo_agent.schema import Account, JudgeContextFact, ObjectCard, Person, PersonProfile, PlaceCard
from hypo_agent.seed.service import SeedService


def write_yaml(path, data):
    path.write_text(yaml.safe_dump(data), encoding='utf-8')


def test_group_attention_contract_and_legacy_digest(ctx, tmp_path):
    wire = {'place_key':'wechat_owner:12345@chatroom', 'title':'样例群', 'kind':'group'}
    assert PlaceCard.model_validate(wire).attention == 'normal'
    migrated = PlaceCard.model_validate({**wire, 'attention':'digest'})
    assert migrated.model_dump()['attention'] == 'watch' and migrated.digest is True
    topics = ['x' * 500] * 64
    hint = 'x' * 2000
    full = PlaceCard.model_validate(wire | {'watch_topics': topics, 'digest_hint': hint})
    assert full.watch_topics == topics and full.digest_hint == hint
    for fields in ({'attention': 'wrong'}, {'watch_topics': topics + ['x']},
                   {'watch_topics': ['x' * 501]}, {'digest_hint': hint + 'x'}):
        with pytest.raises(ValidationError):
            PlaceCard.model_validate(wire | fields)
    svc = SeedService(ctx.store)
    write_yaml(tmp_path / 'places.yaml', {'places':[wire]})
    assert len(svc.apply(tmp_path, fill_only=True).added) == 1
    raw = wire | {'attention':'digest', 'allow_assistant_speak': False}
    import json
    ctx.store.db.execute('UPDATE places SET data=? WHERE id=?', (json.dumps(raw), wire['place_key']))
    overlay = tmp_path / 'interview-overrides'
    overlay.mkdir()
    write_yaml(overlay / 'overrides.yaml', {'places':{wire['place_key']:{'attention':'active','digest':True,
        'watch_topics':['课程'], 'digest_hint':'仅夜间汇总','knowledge_capture':True,'mention_followup_tier':'teacher'}}})
    assert len(svc.apply(overlay, interview_overrides=True).overwritten) == 1
    place = ctx.store.places.require(wire['place_key'])
    assert place.attention == 'active' and place.digest and place.knowledge_capture
    assert place.mention_followup_tier == 'teacher' and place.watch_topics == ['课程']
    assert place.allow_assistant_speak is False
    assert not svc.apply(overlay, interview_overrides=True).overwritten


def test_fill_withholds_unverified_accounts_from_privileged_people(ctx, tmp_path):
    owner = ctx.owner()
    new = Account(channel_id='synthetic', account='new-account')
    verified = Account(channel_id='synthetic', account='verified', confirmed_ref='owner-account:interview-1')
    rows = [Person(id='p_plain', name='陌生人', accounts=[new]),
            Person(id='p_granted', name='已确认', global_level=2, confirmed_by_owner=True,
                   accounts=[new.model_copy(update={'account':'new-privileged'}), verified]),
            owner.model_copy(update={'accounts':[*owner.accounts, new.model_copy(update={'account':'owner-new'})]})]
    write_yaml(tmp_path / 'people.yaml', {'persons':[p.model_dump(mode='json') for p in rows]})
    svc = SeedService(ctx.store)
    svc.apply(tmp_path, fill_only=True)
    assert ctx.store.persons.require('p_plain').accounts == [new]
    granted = ctx.store.persons.require('p_granted')
    # 导入文件自带的 confirmed_ref 只是字符串，不能让账号直接生效：有权限的人物一律进待核对。
    assert granted.accounts == []
    assert [a.account for a in granted.pending_accounts] == ['new-privileged', 'verified']
    assert all(a.confirmed_ref is None for a in granted.pending_accounts)
    assert ctx.owner().accounts == owner.accounts and ctx.owner().pending_accounts[-1].account == 'owner-new'
    # 明确选择覆盖也不能把此前只用来认人的账号随权限带上去，diff 显示移入待核对。
    upgraded = rows[0].model_copy(update={'global_level':1})
    write_yaml(tmp_path / 'people.yaml', {'persons':[upgraded.model_dump(mode='json')]})
    fields = {x.field for x in svc.diff(tmp_path).conflicts[0].fields}
    assert {'accounts','pending_accounts','global_level'} <= fields
    svc.apply(tmp_path, ['p_plain'])
    p = ctx.store.persons.require('p_plain')
    assert p.global_level == 1 and p.accounts == [] and p.pending_accounts == [new]


def test_seed_policy_fill_and_interview_priority(ctx, tmp_path):
    quiet = ctx.store.places.require("sim_qq:project-group")
    quiet.allow_assistant_speak = False
    ctx.store.places.put(quiet)
    person = ctx.owner()
    person.profile = PersonProfile(relationship="本人")
    ctx.store.persons.put(person)
    service = SeedService(ctx.store)
    key = "sim_wechat:sample-group"
    write_yaml(tmp_path / "places.yaml", {"places": [
        {"place_key": quiet.place_key, "title": quiet.title, "kind": "group", "speak_policy": "authorized"},
        {"place_key": key, "title": "新群", "kind": "group", "speak_policy": "authorized"},
    ]})
    service.apply(tmp_path, fill_only=True)
    assert ctx.store.places.require(quiet.place_key).allow_assistant_speak is False
    assert ctx.store.places.require(quiet.place_key).speak_policy is None
    assert ctx.store.places.require(key).allow_assistant_speak is True

    write_yaml(tmp_path / "overrides.yaml", {
        "places": {quiet.place_key: {"speak_policy": "authorized", "profile": {"tone": "简明"}}},
        "persons": {person.id: {"profile": {"priority": "vip"}}},
    })
    assert len(service.apply(tmp_path, interview_overrides=True).overwritten) == 2
    saved = ctx.store.places.require(quiet.place_key)
    assert saved.speak_policy == "authorized" and saved.allow_assistant_speak is True
    assert saved.profile.tone == "简明"
    assert ctx.store.persons.require(person.id).profile == PersonProfile(relationship="本人", priority="vip")


def test_seed_preserves_existing_chime_in_and_applies_explicit_updates(ctx, tmp_path):
    key = "sim_qq:project-group"
    place = ctx.store.places.require(key)
    place.chime_in = True
    ctx.store.places.put(place)
    service = SeedService(ctx.store)
    row = {"place_key": key, "title": "改名后的群", "kind": "group", "speak_policy": "authorized",
           "profile": {"purpose": "讨论工程方案"}}
    new = {**row, "place_key": "sim_qq:new-group", "chime_in": True}
    path = tmp_path / "places.yaml"
    write_yaml(path, {"places": [{**row, "chime_in": False}, new]})
    service.apply(tmp_path, fill_only=True)
    filled = ctx.store.places.require(key)
    assert filled.profile.purpose == "讨论工程方案" and filled.chime_in is True
    assert ctx.store.places.require(new["place_key"]).chime_in is True

    write_yaml(path, {"places": [row]})
    diff, = service.diff(tmp_path).conflicts
    assert "chime_in" not in {change.field for change in diff.fields}
    assert len(service.apply(tmp_path, [key]).overwritten) == 1
    assert ctx.store.places.require(key).title == row["title"]
    assert ctx.store.places.require(key).chime_in is True

    write_yaml(path, {"places": [{**row, "chime_in": False}]})
    assert len(service.apply(tmp_path, [key]).overwritten) == 1
    assert ctx.store.places.require(key).chime_in is False

    write_yaml(tmp_path / "overrides.yaml", {"places": {key: {"chime_in": True}}})
    assert len(service.apply(tmp_path, interview_overrides=True).overwritten) == 1
    assert ctx.store.places.require(key).chime_in is True


def test_interview_only_changes_existing_context_summary(ctx, tmp_path):
    from datetime import timedelta
    when = ctx.now()
    fact = JudgeContextFact(summary='旧摘要', person_ids=[ctx.owner().id], observed_at=when,
        expires_at=when + timedelta(days=1))
    old = ObjectCard(id='obj_interview_example', type='context', version=1, updated_at=when,
        title='不能更名', body='不能覆盖正文', source_refs=['previous-source'], judge_context=fact)
    ctx.store.objects.put(old)
    incoming = old.model_dump(mode='json')
    incoming.update(title='尝试更名', body='', source_refs=['new-source'])
    incoming['judge_context'].update(summary='新摘要', person_ids=[], place_keys=['synthetic:unregistered'])
    write_yaml(tmp_path / 'overrides.yaml', {'objects':[incoming]})
    svc = SeedService(ctx.store)
    assert [f.field for f in svc.diff(tmp_path, interview_overrides=True).conflicts[0].fields] == ['judge_context.summary']
    result = svc.apply(tmp_path, interview_overrides=True)
    assert Path(result.history_dir, 'previous.yaml').exists()
    final = ctx.store.objects.require(old.id)
    assert final.body == old.body and final.title == old.title and final.source_refs == old.source_refs
    assert final.judge_context == fact.model_copy(update={'summary':'新摘要'})


@pytest.mark.asyncio
async def test_imported_ref_is_ignored_and_only_explicit_console_check_promotes(ctx, tmp_path):
    import httpx
    from fastapi import FastAPI
    from hypo_agent.core.app import install_errors
    person = Person(id='p_teacher', name='老师', global_level=2, confirmed_by_owner=True,
                    accounts=[Account(channel_id='synthetic', account='first')])
    write_yaml(tmp_path / 'people.yaml', {'persons':[person.model_dump(mode='json')]})
    svc = SeedService(ctx.store)
    svc.apply(tmp_path, fill_only=True)
    forged = Account(channel_id='synthetic', account='forged', confirmed_ref='owner-account:made-up-1')
    # 明确覆盖也一样：导入字符串不是证据，账号进待核对。
    write_yaml(tmp_path / 'people.yaml', {'persons':[person.model_copy(update={'accounts':[*person.accounts, forged]}).model_dump(mode='json')]})
    svc.apply(tmp_path, ['p_teacher'])
    stored = ctx.store.persons.require('p_teacher')
    # 新建的有权限人物：首个账号也待核对。
    assert stored.accounts == []
    assert stored.pending_accounts == [person.accounts[0], forged.model_copy(update={'confirmed_ref': None})]
    app = FastAPI()
    install_errors(app)
    ctx.console.register(app)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test',
            headers={'Authorization': f'Bearer {ctx.config.current.runtime.console_token}'}) as client:
        missing = await client.post('/v1/console/persons/p_teacher/accounts/verify', json={'channel_id':'synthetic','account':'nope'})
        assert missing.status_code == 404
        response = await client.post('/v1/console/persons/p_teacher/accounts/verify', json={'channel_id':'synthetic','account':'forged'})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body['confirmed_ref'] == 'owner-account:' + body['journal_id'] and body['pending_count'] == 1
    verified = ctx.store.persons.require('p_teacher')
    assert [a.account for a in verified.accounts] == ['forged'] and [a.account for a in verified.pending_accounts] == ['first']
    entry = ctx.store.journal.require(body['journal_id'])
    assert entry.detail['operation'] == 'account_verify' and entry.refs.person_id == 'p_teacher'
    # 之后再导入同一文件：库里系统生成的证据保留，不会被导入值覆盖或清掉。
    svc.apply(tmp_path, ['p_teacher'])
    again = ctx.store.persons.require('p_teacher')
    assert next(a for a in again.accounts if a.account == 'forged').confirmed_ref == body['confirmed_ref']


def test_only_empty_store_trusts_initial_roster_and_journals_it(tmp_path):
    from contextlib import closing
    from hypo_agent.store import Store
    owner = Person(id='p_owner', name='本人', is_owner=True, confirmed_by_owner=True,
                   accounts=[Account(channel_id='synthetic', account='owner-1', confirmed_ref='owner-account:fake-1')])
    teacher = Person(id='p_t', name='老师', global_level=2, accounts=[Account(channel_id='synthetic', account='t-1')])
    source = tmp_path / 'seed'
    source.mkdir()
    write_yaml(source / 'people.yaml', {'persons':[owner.model_dump(mode='json'), teacher.model_dump(mode='json')]})
    def trusted(store):
        return [e for e in store.journal.list(limit=None) if e.detail.get('operation') == 'seed_trusted_install']
    with closing(Store(tmp_path / 'db')) as store:
        SeedService(store).apply(source)
        assert [a.account for a in store.persons.require('p_t').accounts] == ['t-1']
        assert store.persons.require('p_owner').accounts[0].confirmed_ref is None  # 首装也不收导入的证据字符串
        entry, = trusted(store)
        assert entry.summary.startswith('首装受信') and entry.detail['accounts'] == 2
        # 非空库：不走首装路径，新的有权限人物账号进待核对，也不再记首装受信。
        newcomer = Person(id='p_n', name='新老师', global_level=1, accounts=[Account(channel_id='synthetic', account='n-1')])
        write_yaml(source / 'people.yaml', {'persons':[owner.model_dump(mode='json'), teacher.model_dump(mode='json'),
                                                       newcomer.model_dump(mode='json')]})
        SeedService(store).apply(source)
        added = store.persons.require('p_n')
        assert added.accounts == [] and [a.account for a in added.pending_accounts] == ['n-1']
        assert len(trusted(store)) == 1
