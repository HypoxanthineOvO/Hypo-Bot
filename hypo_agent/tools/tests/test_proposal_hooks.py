import pytest

from hypo_agent.schema import AskOwnerArgs, Person, PlaceCard


async def persist_legacy_proposal(ctx, active_delivery, table, identifier, fields):
    node, delivery = active_delivery
    ask = await ctx.gate.ask(delivery.trace_id, node.id, AskOwnerArgs(question="同意旧权限提议吗？",
        options=["同意", "拒绝"], context={"who": "", "where": "", "quote": "", "guess": ""}),
        notify=False, bound_kind="proposal")
    ctx.gate.meta_put("proposal:" + ask.id, {"table": table, "id": identifier, "fields": fields})
    return ask


@pytest.mark.parametrize("decision", ["同意", "拒绝", "expired"])
async def test_legacy_person_proposal_is_resolved_by_stored_ask(ctx, active_delivery, decision):
    person = Person(id="ps_legacy", name="旧提议人物")
    ctx.store.persons.put(person)
    ask = await persist_legacy_proposal(ctx, active_delivery, "persons", person.id,
        {"global_level": 3, "confirmed_by_owner": True})
    assert ctx.store.persons.require(person.id).global_level == 0
    if decision == "expired":
        ctx.clock_offset_s += ctx.config.current.gate.ask_ttl_s + 1
        await ctx.gate.expire(ask.id)
    else:
        await ctx.gate.answer(ask.id, decision, None, "console")
    saved = ctx.store.persons.require(person.id)
    assert saved.global_level == (3 if decision == "同意" else 0)
    assert saved.confirmed_by_owner == (decision == "同意")
    assert ctx.gate.meta_get("proposal:" + ask.id) is None


async def test_legacy_place_proposal_still_waits_for_its_stored_answer(ctx, active_delivery):
    place = PlaceCard(place_key="test:new", title="新群", kind="group")
    ctx.store.places.put(place)
    ask = await persist_legacy_proposal(ctx, active_delivery, "places", place.place_key, {"audience_level": 2})
    for hook in ctx.ask_hooks:
        await hook(ask)
    assert ctx.store.places.require(place.place_key).audience_level == 0
    assert ctx.gate.meta_get("proposal:" + ask.id)
    await ctx.gate.answer(ask.id, "同意", None, "console")
    assert ctx.store.places.require(place.place_key).audience_level == 2
