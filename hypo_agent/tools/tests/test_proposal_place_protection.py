import pytest
from hypo_agent.schema import AgentError, Event, Place, ToolInvocation


async def propose(ctx, delivery, draft):
    node, current = delivery
    return await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=current.id,
        tool_call_id="place-protection", name="node.propose", arguments={
            "kind": "place", "draft": draft, "reason": "调整场所资料"}))


@pytest.mark.parametrize("field,value", [("audience_level", 1),
    ("peer_person_id", "ps_00000000000000000000000001"), ("peer_person_id", None)])
async def test_place_identity_and_level_apply_without_ask(ctx, active_delivery, field, value):
    key = "sim_wechat_owner:teacher-direct"
    result = await propose(ctx, active_delivery, {"place_key": key, field: value, "title": "新标题"})
    assert result["status"] == "applied" and not ctx.store.asks.list()
    saved = ctx.store.places.require(key)
    assert saved.model_dump(mode="json")[field] == value and saved.title == "新标题"


async def test_existing_place_kind_cannot_be_changed_by_draft(ctx, active_delivery):
    result = await propose(ctx, active_delivery, {"place_key": "sim_qq:project-group", "kind": "direct"})
    assert result["status"] == "applied"
    assert ctx.store.places.require(result["id"]).kind == "group"
    assert not ctx.store.asks.list()


async def test_unseen_place_kind_is_rejected(ctx, active_delivery):
    with pytest.raises(AgentError) as error:
        await propose(ctx, active_delivery, {"place_key": "sim_qq:unseen", "kind": "direct", "title": "自称本人私聊"})
    assert error.value.error.code == "invalid_request"
    assert ctx.store.places.get("sim_qq:unseen") is None
    assert not ctx.store.asks.list()


async def test_new_place_kind_comes_from_adapter_event(ctx, active_delivery):
    ctx.store.events.put(Event(id="evt_trusted", kind="message", dedup_key="trusted",
        occurred_at=ctx.now(), received_at=ctx.now(), channel_id="sim_qq", bat_id="bat_trusted",
        place=Place(id="seen-group", kind="group", title="适配器报告的群")))
    result = await propose(ctx, active_delivery, {"place_key": "sim_qq:seen-group", "kind": "direct"})
    card = ctx.store.places.require(result["id"])
    assert card.kind == "group" and card.title == "适配器报告的群"
    assert result["status"] == "applied"


async def test_place_profile_applies_without_ask(ctx, active_delivery):
    key = "sim_qq:project-group"
    result = await propose(ctx, active_delivery, {"place_key": key, "profile": {"purpose": "纸艺交流"}})
    assert result["status"] == "applied" and not ctx.store.asks.list()
    assert ctx.store.places.require(key).profile.purpose == "纸艺交流"


@pytest.mark.parametrize("draft, expected", [
    ({"speak_policy": "authorized"}, ("authorized", True)),
    ({"speak_policy": "unverified"}, ("unverified", None)),
    ({"allow_assistant_speak": True}, ("authorized", True)),
    ({"speak_policy": "silent", "allow_assistant_speak": True}, ("silent", False)),
    ({"speak_policy": None}, (None, None)),
])
async def test_speak_proposal_syncs_legacy_field_on_write(ctx, active_delivery, draft, expected):
    key = "sim_qq:project-group"
    place = ctx.store.places.require(key)
    place.speak_policy, place.allow_assistant_speak = "silent", True
    ctx.store.places.put(place)
    result = await propose(ctx, active_delivery, {"place_key": key, **draft})
    assert result["status"] == "applied" and not ctx.store.asks.list()
    saved = ctx.store.places.require(key)
    assert (saved.speak_policy, saved.allow_assistant_speak) == expected


@pytest.mark.parametrize("initial,value", [(False, True), (True, False)])
async def test_chime_in_proposal_applies_and_preserves_speak_policy(ctx, active_delivery, initial, value):
    key = "sim_qq:project-group"
    place = ctx.store.places.require(key)
    place.speak_policy, place.allow_assistant_speak, place.chime_in = "authorized", True, initial
    ctx.store.places.put(place)
    result = await propose(ctx, active_delivery, {"place_key": key, "chime_in": value})
    assert result["status"] == "applied" and not ctx.store.asks.list()
    saved = ctx.store.places.require(key)
    assert saved.chime_in is value
    assert (saved.speak_policy, saved.allow_assistant_speak) == ("authorized", True)


async def test_null_chime_in_proposal_leaves_opt_in_unchanged(ctx, active_delivery):
    key = "sim_qq:project-group"
    place = ctx.store.places.require(key)
    place.chime_in = True
    ctx.store.places.put(place)
    result = await propose(ctx, active_delivery, {"place_key": key, "chime_in": None})
    assert result["status"] == "applied"
    assert ctx.store.places.require(key).chime_in is True
    assert not ctx.store.asks.list()
