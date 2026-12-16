import pytest
from hypo_agent.schema import AgentError, AskOwnerArgs, Label
from .test_proposal_people_protection import propose as person_proposal
from .test_proposal_node_protection import propose as node_proposal
from .test_proposals import call


async def test_approval_does_not_remove_labels_added_while_waiting(ctx, active_delivery):
    card = ctx.store.nodes.require("nd_00000000000000000000000002")
    node, delivery = active_delivery
    ask = await ctx.gate.ask(delivery.trace_id, node.id, AskOwnerArgs(question="同意旧节点提议吗？",
        options=["同意", "拒绝"], context={"who": "", "where": "", "quote": "", "guess": ""}),
        notify=False, bound_kind="proposal")
    ctx.gate.meta_put("proposal:" + ask.id, {"table": "nodes", "id": card.id,
        "fields": {"base_labels": []}, "removed_labels": [label.model_dump() for label in card.base_labels]})
    later = Label(info_class="money")
    current = ctx.store.nodes.require(card.id)
    current.base_labels.append(later)
    ctx.store.nodes.put(current)
    await ctx.gate.answer(ask.id, "同意", None, "console")
    assert ctx.store.nodes.require(card.id).base_labels == [later]


async def test_same_label_without_explicit_null_is_not_a_removal(ctx, active_delivery):
    card = ctx.store.nodes.require("nd_00000000000000000000000004")
    result = await node_proposal(ctx, active_delivery, {"id": card.id,
        "base_labels": [{"info_class": "unclassified"}]})
    assert result["status"] == "applied"
    assert not ctx.store.asks.list()


async def test_owner_transfer_rolls_back_as_a_unit(ctx, active_delivery, monkeypatch):
    old = next(person for person in ctx.store.persons.list() if person.is_owner)
    target = ctx.store.persons.require("ps_00000000000000000000000002")
    put = ctx.store.persons.put
    def fail_when_promoting(person, *args):
        if person.id == target.id and person.is_owner:
            raise RuntimeError("模拟写入失败")
        return put(person, *args)
    monkeypatch.setattr(ctx.store.persons, "put", fail_when_promoting)
    with pytest.raises(AgentError, match="本地工具执行失败"):
        await person_proposal(ctx, active_delivery, {"id": target.id, "is_owner": True})
    assert [person.id for person in ctx.store.persons.list(is_owner=True)] == [old.id]
    assert not ctx.store.persons.require(target.id).is_owner


async def test_account_conflict_is_checked_before_direct_write(ctx, active_delivery):
    owner = next(person for person in ctx.store.persons.list() if person.is_owner)
    account = {"channel_id": "sim_qq", "account": "claimed-while-waiting"}
    other = ctx.store.persons.require("ps_00000000000000000000000004")
    await person_proposal(ctx, active_delivery, {"id": other.id, "accounts": [account]}, key="claim")
    with pytest.raises(AgentError, match="已经登记给其他人"):
        await person_proposal(ctx, active_delivery, {"id": owner.id,
            "accounts": [*[item.model_dump() for item in owner.accounts], account]})
    assert ctx.store.persons.require(owner.id).accounts == owner.accounts


async def test_rule_cannot_be_changed_through_proposals(ctx, active_delivery):
    before = ctx.store.rules.require("money").model_dump()
    with pytest.raises(AgentError) as error:
        await call(ctx, active_delivery, "node.propose", {"kind": "rule", "draft": {
            "info_class": "money", "never": False}, "reason": "尝试改规章"}, "rule-bypass")
    assert error.value.error.code == "invalid_request"
    assert ctx.store.rules.require("money").model_dump() == before
