import pytest
from hypo_agent.schema import ToolInvocation, AgentError, Event, Place


async def call(ctx, active_delivery, name, arguments, key):
    node, delivery = active_delivery
    return await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id,
        tool_call_id=key, name=name, arguments=arguments))


@pytest.mark.asyncio
async def test_person_draft_core_id_and_protected_fields(ctx, active_delivery):
    args = {"draft": {"name": "新同事", "global_level": 3, "confirmed_by_owner": True,
        "relations": [{"node_id": ctx.nodes.director().id, "level": 2}]}, "reason": "提议登记同事"}
    result = await call(ctx, active_delivery, "people.propose", args, "new-person")
    assert result["id"].startswith("ps_") and result["status"] == "applied"
    person = ctx.store.persons.require(result["id"])
    assert person.global_level == 3 and person.confirmed_by_owner
    assert person.relations[0].level == 2
    assert not ctx.store.asks.list()
    assert await call(ctx, active_delivery, "people.propose", args, "new-person") == result
    updated = await call(ctx, active_delivery, "people.propose",
        {"draft": {"id": person.id, "note": "补充备注"}, "reason": "完善背景"}, "update-person")
    assert updated["status"] == "applied" and ctx.store.persons.require(person.id).note == "补充备注"
    with pytest.raises(AgentError) as error:
        await call(ctx, active_delivery, "people.propose",
            {"draft": {"id": "ps_missing", "note": "不存在"}, "reason": "修改"}, "missing")
    assert error.value.error.code == "not_found"


@pytest.mark.asyncio
async def test_node_and_place_drafts(ctx, active_delivery):
    result = await call(ctx, active_delivery, "node.propose", {"kind": "node", "draft": {
        "name": "新领域", "kind": "manager", "scope": "管理演示领域"}, "reason": "分工"}, "new-node")
    assert result["id"].startswith("nd_") and result["status"] == "applied"
    ctx.store.events.put(Event(id="evt_new_group", kind="message", dedup_key="new-group",
        occurred_at=ctx.now(), received_at=ctx.now(), channel_id="sim_qq", bat_id="bat_new_group",
        place=Place(id="new-group", kind="group", title="新群")))
    place = await call(ctx, active_delivery, "node.propose", {"kind": "place", "draft": {
        "place_key": "sim_qq:new-group", "title": "新群", "kind": "group", "audience_level": 3},
        "reason": "登记新群"}, "new-place")
    assert place["status"] == "applied" and not ctx.store.asks.list()
    assert ctx.store.places.require(place["id"]).audience_level == 3
    assert ctx.store.places.require(place["id"]).tags == []
    await call(ctx, active_delivery, "node.propose", {"kind": "place", "draft": {
        "place_key": place["id"], "tags": ["同学", "AI"]}, "reason": "登记群标签"}, "place-tags")
    await call(ctx, active_delivery, "node.propose", {"kind": "place", "draft": {
        "place_key": place["id"], "title": "新群名"}, "reason": "更新群名"}, "place-title")
    assert ctx.store.places.require(place["id"]).tags == ["同学", "AI"]
    with pytest.raises(AgentError) as error:
        await call(ctx, active_delivery, "node.propose", {"kind": "place", "draft": {},
            "reason": "缺少场所身份"}, "bad-place")
    assert error.value.error.code == "invalid_request"
