from datetime import datetime

import pytest
import yaml

from hypo_agent.schema import AgentError, PersonProfile
from hypo_agent.seed.service import SeedService


def test_fill_then_interview_only_updates_approved_fields(ctx, tmp_path):
    svc = SeedService(ctx.store)
    old = ctx.store.persons.require('ps_00000000000000000000000002')
    old.profile = PersonProfile(relationship='已确认关系', aliases=['已登记称呼'], is_teacher=False)
    ctx.store.persons.put(old)
    key = 'sim_qq:project-group'
    place = ctx.store.places.require(key)
    place.attention = 'watch'
    place.digest = True
    ctx.store.places.put(place)
    (tmp_path / 'profiles.yaml').write_text(yaml.safe_dump({'persons': [{'id': old.id, 'name': '不得覆盖姓名',
        'global_level': 0, 'accounts': [{'channel_id': 'other', 'account': 'synthetic'}],
        'profile': {'relationship': '历史关系', 'aliases': ['历史外号'], 'role': '补登记角色', 'is_teacher': True}}],
        'places': [{'place_key': key, 'title': '不得覆盖标题', 'kind': 'group', 'audience_level': 4, 'attention': 'folded'}]}))
    filled = svc.apply(tmp_path, fill_only=True)
    assert filled.history_dir and len(filled.overwritten) == 1
    p = ctx.store.persons.require(old.id)
    assert p.name == old.name and p.global_level == old.global_level and p.accounts == old.accounts
    assert p.pending_accounts[0].account == 'synthetic'
    assert p.profile == old.profile.model_copy(update={'role': '补登记角色'})
    assert ctx.store.places.require(key) == place
    overlay = tmp_path / 'interview'
    overlay.mkdir()
    path = overlay / 'overrides.yaml'
    changes = {'persons': {old.id: {'profile': {'is_teacher': True, 'followup_tier': 'teacher'}}},
               'places': {key: {'attention': 'folded', 'audience_level': 1}}}
    path.write_text(yaml.safe_dump(changes))
    approved = svc.apply(overlay, interview_overrides=True)
    from pathlib import Path
    versions = yaml.safe_load((Path(approved.history_dir) / 'previous.yaml').read_text())
    assert versions['persons'][0]['profile']['is_teacher'] is False
    assert versions['places'][0]['attention'] == 'watch' and versions['places'][0]['digest'] is True
    p = ctx.store.persons.require(old.id)
    assert p.profile.followup_tier == 'teacher' and p.profile.is_teacher is True
    assert p.profile.relationship == '已确认关系' and p.profile.aliases == ['已登记称呼']
    assert ctx.store.places.require(key).attention == 'folded' and ctx.store.places.require(key).audience_level == 1
    changes['persons'][old.id]['accounts'] = []
    path.write_text(yaml.safe_dump(changes))
    with pytest.raises(AgentError, match='未获准'):
        svc.apply(overlay, interview_overrides=True)
    assert ctx.store.persons.require(old.id).accounts == old.accounts
