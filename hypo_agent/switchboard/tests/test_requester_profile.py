import pytest

from hypo_agent.runtime.context_inject import delivery_facts, load_snapshot, prepare_context, with_delivery_facts
from hypo_agent.schema import Delivery, Person

from .helpers import accept, mock_effects, pump


@pytest.mark.parametrize("kind", ["director", "manager", "chat"])
async def test_requester_profile_is_scoped_and_serializable(ctx, kind):
    mock_effects(ctx)
    director = ctx.nodes.director()
    manager = next(node for node in ctx.store.nodes.list() if node.kind == "manager")
    node = {"director": director, "manager": manager}.get(kind) or director.model_copy(update={"kind": kind})
    person = ctx.store.persons.put(Person(id="ps_requester", name="林同学", confirmed_by_owner=True,
        note="项目协作者" * 150, accounts=[{"channel_id": "sim_qq", "account": "profile-account"}],
        relations=[{"node_id": manager.id, "level": 2}],
        profile={"relationship": "同学", "aliases": ["私下称呼"]}))
    batch = await pump(ctx, await accept(ctx, account="profile-account", text="你好", mention=True))
    delivery, = ctx.store.deliveries.list(trace_id=batch.id)
    expected = {
        "person_id": person.id, "name": "林同学", "relationship": "同学",
    }
    prepare_context(ctx, node, delivery, "test-session")
    outgoing = with_delivery_facts(ctx, node, delivery)
    wire_facts = Delivery.model_validate_json(outgoing.model_dump_json()).facts
    for facts in (delivery_facts(ctx, node, delivery), load_snapshot(ctx.store, delivery.id)["delivery_facts"], wire_facts):
        assert facts["requester_known"] is True
        if kind == "chat":
            assert "requester_profile" not in facts
        else:
            assert facts["requester_profile"] == expected

    if kind != "chat":
        person.name = "林老师"
        ctx.store.persons.put(person)
        retried = with_delivery_facts(ctx, node, outgoing)
        assert retried.facts["requester_profile"] == {**expected, "name": "林老师"}
        assert load_snapshot(ctx.store, delivery.id)["delivery_facts"]["requester_profile"] == expected
        as_chat = with_delivery_facts(ctx, director.model_copy(update={"kind": "chat"}), outgoing)
        assert "requester_profile" not in as_chat.facts


async def test_unknown_requester_cannot_use_a_known_display_name(ctx):
    mock_effects(ctx)
    ctx.store.persons.put(Person(id="ps_known", name="测试发言人", confirmed_by_owner=True,
        accounts=[{"channel_id": "sim_qq", "account": "known-account"}]))
    batch = await pump(ctx, await accept(ctx, account="unknown-account", text="你好", mention=True))
    delivery, = ctx.store.deliveries.list(trace_id=batch.id)
    facts = with_delivery_facts(ctx, ctx.nodes.director(), delivery).facts
    assert facts["requester_known"] is False
    assert "requester_profile" not in facts
