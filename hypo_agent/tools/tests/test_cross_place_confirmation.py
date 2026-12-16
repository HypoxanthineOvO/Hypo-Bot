import pytest

from hypo_agent.inbox.paired_places import save_paired_places
from hypo_agent.schema import AgentError, PlaceCard, ToolInvocation


@pytest.mark.parametrize("same", [True, False])
async def test_tool_confirms_only_cross_group_sends(ctx, active_delivery, adapter_mock, same):
    node, delivery = active_delivery
    source, target = "sim_wechat:fixture-a@chatroom", "sim_wechat:fixture-b@chatroom"
    ctx.config.current.gate.enforce_label_levels = False
    for key in (source, target):
        ctx.store.places.put(PlaceCard(place_key=key, title="测试群", kind="group", speak_policy="authorized"))
    delivery.reply_place = source
    ctx.store.deliveries.put(delivery)
    args = {"target": {"place": source if same else target}, "content": [{"type": "text", "text": "测试"}]}

    async def send(call, **options):
        return await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id=call,
                                      name="outbox.send", arguments={**args, **options}))

    if not same:
        with pytest.raises(AgentError, match="confirm_cross_place=true"):
            await send("unconfirmed")
        assert not adapter_mock.sent
        assert (await send("confirmed", confirm_cross_place=True))["status"] == "sent"
    else:
        assert (await send("same"))["status"] == "sent"


def test_verified_pair_is_exempt(ctx, active_delivery):
    from hypo_agent.schema import OutboxSendArgs
    from hypo_agent.tools.dispatch import _confirm_cross_place

    _, delivery = active_delivery
    source, target = "sim_wechat:fixture-a@chatroom", "sim_wechat_owner:fixture-b@chatroom"
    save_paired_places(ctx.store, source, target)
    delivery.reply_place = source
    args = OutboxSendArgs(target={"place": target}, content=[{"type": "text", "text": "测试"}])
    _confirm_cross_place(ctx, delivery, args)
