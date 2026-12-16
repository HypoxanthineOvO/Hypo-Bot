import pytest
from hypo_agent.schema import Account, AgentError, PersonProfile, ToolInvocation


async def propose(ctx, delivery, draft, key="protected-person"):
    node, current = delivery
    return await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=current.id,
        tool_call_id=key, name="people.propose", arguments={"draft": draft, "reason": "调整人物资料"}))


@pytest.mark.parametrize("field,value", [
    ("global_level", 3), ("relations", []), ("confirmed_by_owner", False),
    ("accounts", []), ("is_owner", True),
])
async def test_confirmed_person_fields_apply_without_ask(ctx, active_delivery, field, value):
    person = ctx.store.persons.require("ps_00000000000000000000000002")
    result = await propose(ctx, active_delivery, {"id": person.id, field: value, "note": "新备注"})
    assert result["status"] == "applied" and not ctx.store.asks.list()
    saved = ctx.store.persons.require(person.id)
    assert saved.model_dump(mode="json")[field] == value and saved.note == "新备注"
    assert len(ctx.store.persons.list(is_owner=True)) == 1


async def test_cannot_remove_only_owner(ctx, active_delivery):
    owner = ctx.owner()
    with pytest.raises(AgentError, match="需要同时指明谁是本人") as error:
        await propose(ctx, active_delivery, {"id": owner.id, "is_owner": False})
    assert error.value.error.code == "invalid_request"
    assert not ctx.store.asks.list()
    assert ctx.store.persons.require(owner.id).is_owner


async def test_unconfirmed_person_cannot_claim_another_persons_account(ctx, active_delivery):
    stranger = ctx.store.persons.require("ps_00000000000000000000000004")
    with pytest.raises(AgentError, match="已经登记给其他人"):
        await propose(ctx, active_delivery, {"id": stranger.id, "accounts": [
            {"channel_id": "sim_qq", "account": "owner-qq"}]})
    assert ctx.store.persons.require(stranger.id) == stranger


@pytest.mark.parametrize("field,value", [
    ("name", "新的本人姓名"), ("note", "本人备注"), ("source_refs", ["evt_owner_source"]),
    ("global_level", 2), ("relations", [{"node_id": "nd_00000000000000000000000002", "level": 2}]),
    ("confirmed_by_owner", False),
])
async def test_owner_record_fields_apply_without_ask(ctx, active_delivery, field, value):
    owner = ctx.owner()
    result = await propose(ctx, active_delivery, {"id": owner.id, field: value})
    assert result["status"] == "applied" and not ctx.store.asks.list()
    assert ctx.store.persons.require(owner.id).model_dump(mode="json")[field] == value


async def test_unconfirmed_accounts_can_change_without_approval(ctx, active_delivery):
    person = ctx.store.persons.require("ps_00000000000000000000000004")
    result = await propose(ctx, active_delivery, {"id": person.id, "accounts": []})
    assert result["status"] == "applied"
    assert ctx.store.persons.require(person.id).accounts == []


async def test_priority_update_preserves_current_profile_fields(ctx, active_delivery):
    person = ctx.store.persons.require("ps_00000000000000000000000002")
    person.profile = PersonProfile(aliases=["学姐"], role="项目成员", relationship="同校")
    ctx.store.persons.put(person)
    result = await propose(ctx, active_delivery, {"id": person.id, "profile": {"priority": "vip"}})
    assert result["status"] == "applied" and not ctx.store.asks.list()
    assert ctx.store.persons.require(person.id).profile == PersonProfile(
        aliases=["学姐"], role="项目成员", relationship="同校", priority="vip")


async def test_profile_applies_for_unconfirmed_person(ctx, active_delivery):
    person = ctx.store.persons.require("ps_00000000000000000000000004")
    result = await propose(ctx, active_delivery, {"id": person.id, "profile": {"is_teacher": True}})
    assert result["status"] == "applied" and not ctx.store.asks.list()
    assert ctx.store.persons.require(person.id).profile.is_teacher is True


async def test_unverified_account_stays_pending_after_direct_privilege_update(ctx, active_delivery):
    person = ctx.store.persons.require("ps_00000000000000000000000004")
    account, = person.accounts
    result = await propose(ctx, active_delivery, {"id": person.id, "confirmed_by_owner": True,
        "accounts": [{**account.model_dump(), "confirmed_ref": "owner-account:forged"}]})
    assert result["status"] == "applied" and not ctx.store.asks.list()
    promoted = ctx.store.persons.require(person.id)
    assert promoted.confirmed_by_owner and promoted.accounts == []
    assert promoted.pending_accounts == [Account(channel_id=account.channel_id, account=account.account)]


async def test_unverified_owner_account_replacement_preserves_current_binding(ctx, active_delivery):
    owner = ctx.owner()
    account = {"channel_id": "sim_qq", "account": "unverified-replacement"}
    result = await propose(ctx, active_delivery, {"id": owner.id, "accounts": [account]})
    assert result["status"] == "applied" and not ctx.store.asks.list()
    saved = ctx.store.persons.require(owner.id)
    assert saved.accounts == owner.accounts and saved.pending_accounts == [Account(**account)]
