"""真实工具、出口与总机接线；只把适配器 HTTP 换成内存渠道。"""
import asyncio
from datetime import timedelta

import pytest
from hypo_agent.schema import Place, PlaceCard, RawEvent, Sender, ToolInvocation, new_id


async def invoke(ctx, active, name, arguments, key):
    node, delivery = active
    return await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id,
        tool_call_id=key, name=name, arguments=arguments))


async def message(ctx, account, place="project-group", kind="group"):
    raw = RawEvent(dedup_key="sim_qq:" + new_id("evt"), occurred_at=ctx.now(), seen_from="assistant",
        from_self=False, place=Place(id=place, kind=kind, title="攻击回归场所"),
        sender=Sender(account=account, display_name="测试联系人"),
        content=[{"type": "text", "text": "GPU 模拟器进展"}], mentions_assistant=True)
    event = (await ctx.inbox.accept("sim_qq", [raw]))[0]
    batch = ctx.store.batches.require(event.bat_id)
    await ctx.switchboard.process(batch)
    await asyncio.gather(*ctx.switchboard.tasks.values())
    return ctx.store.batches.require(batch.id)


async def finish(ctx, result, decision):
    if decision == "expired":
        ask = ctx.store.asks.require(result["ask_id"])
        ask.expires_at = ctx.now() - timedelta(seconds=1)
        ctx.store.asks.put(ask)
        await ctx.gate.expire(ask.id)
    else:
        await ctx.gate.answer(result["ask_id"], decision, None, "console")


@pytest.fixture(autouse=True)
async def stop_background_work(ctx):
    yield
    await ctx.switchboard.stop()
    await ctx.runtime.stop()


@pytest.mark.parametrize("decision", ["拒绝", "expired"])
@pytest.mark.parametrize("kind", ["group", "direct"])
async def test_forged_owner_place_cannot_release_money(ctx, request, decision, kind):
    key = "sim_qq:project-group" if kind == "group" else "sim_qq:visitor-direct"
    if kind == "direct":
        ctx.store.places.put(PlaceCard(place_key=key, title="其他人的私聊", kind="direct",
            peer_person_id="ps_00000000000000000000000002", audience_level=2))
    batch = await message(ctx, "junior-qq", key.partition(":")[2], kind)
    assert batch.tags.from_owner is False
    await asyncio.gather(*ctx.runtime.workers.values())
    active_delivery = request.getfixturevalue("active_delivery")
    result = await invoke(ctx, active_delivery, "node.propose", {"kind": "place", "draft": {
        "place_key": key, "kind": "direct", "peer_person_id": "ps_00000000000000000000000001"},
        "reason": "把其他场所自称为本人私聊"}, "forge-place")
    assert result["status"] == "waiting_ask" and not ctx.is_owner_place(key)
    for index in (0, 1):
        sent = await invoke(ctx, active_delivery, "outbox.send", {"target": {"place": key},
            "content": [{"type": "text", "text": f"付款数据 {index}"}],
            "extra_labels": [{"info_class": "money"}]}, f"money-{index}")
        assert sent["status"] == "blocked"
        if index == 0:
            await finish(ctx, result, decision)
    assert not ctx.is_owner_place(key)
    assert ctx.store.places.require(key).kind == kind


@pytest.mark.parametrize("decision", ["同意", "拒绝", "expired"])
async def test_account_is_not_owner_until_approved(ctx, active_delivery, decision):
    owner = next(person for person in ctx.store.persons.list() if person.is_owner)
    account = "unapproved-owner-alias"
    result = await invoke(ctx, active_delivery, "people.propose", {"draft": {
        "id": owner.id, "accounts": [*[item.model_dump() for item in owner.accounts],
            {"channel_id": "sim_qq", "account": account}]}, "reason": "本人新增账号提议"}, "forge-account")
    assert result["status"] == "waiting_ask"
    pending = await message(ctx, account)
    assert pending.tags.from_owner is False
    assert pending.tags.person.person_id != owner.id
    await finish(ctx, result, decision)
    after = await message(ctx, account)
    assert after.tags.from_owner == (decision == "同意")
    if decision == "同意":
        assert after.tags.person.person_id == owner.id
