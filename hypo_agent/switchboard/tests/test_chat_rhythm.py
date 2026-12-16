from hypo_agent.config.models import RoutingConfig
from hypo_agent.schema import Place, PlaceCard, RawEvent, Rhythm, Sender, new_id
from hypo_agent.switchboard.routing import GROUP_PLAYFUL

from .helpers import mock_effects, pump


def message(ctx, room, kind="group", *, reply_to=None, self_echo=False, account="junior-qq"):
    return RawEvent(dedup_key=f"sim_qq:{new_id('evt')}", occurred_at=ctx.now(), seen_from="assistant",
                    from_self=self_echo, place=Place(id=room, title="测试场所", kind=kind),
                    sender=Sender(account=account, display_name="群友"),
                    content=[{"type": "text", "text": "继续讨论"}], reply_to=reply_to)


async def accept(ctx, room, kind="group", **kwargs):
    event, = await ctx.inbox.accept("sim_qq", [message(ctx, room, kind, **kwargs)])
    return event


async def test_group_and_direct_rhythms_apply_at_ingress(ctx):
    rhythm = RoutingConfig.model_validate({
        "rhythm": {"window_s": 8, "max_wait_s": 20, "batch_direct": True},
        "group_rhythm": {"window_s": 15, "max_wait_s": 40},
    })
    ctx.config.current.routing = rhythm
    with ctx.store.transaction():
        raw = message(ctx, "unregistered")
        group = ctx.inbox.save(ctx.inbox.new_event("sim_qq", raw))
    assert ctx.store.places.get("sim_qq:unregistered") is None
    direct = await accept(ctx, "direct-rhythm", "direct")
    for event, expected in ((group, (15, 40)), (direct, (8, 20))):
        batch = ctx.store.batches.require(event.bat_id)
        recorded = ctx.switchboard.batch_rhythm(batch)
        assert (recorded["window_s"], recorded["max_wait_s"]) == expected

    ctx.clock_offset_s += 9
    assert (await accept(ctx, "unregistered")).bat_id == group.bat_id
    assert (await accept(ctx, "direct-rhythm", "direct")).bat_id != direct.bat_id
    assert ctx.store.batches.require(direct.bat_id).close_reason == "window"
    assert ctx.store.batches.require(group.bat_id).status == "open"


async def test_place_override_and_unconfigured_group_fallback(ctx):
    cfg = ctx.config.current.routing
    cfg.rhythm = Rhythm(window_s=8, max_wait_s=20)
    legacy = await accept(ctx, "legacy-rhythm")
    assert cfg.group_rhythm is None
    assert ctx.switchboard.batch_rhythm(ctx.store.batches.require(legacy.bat_id))["window_s"] == 8

    cfg.group_rhythm = Rhythm(window_s=15, max_wait_s=40)
    ctx.store.places.put(PlaceCard(place_key="sim_qq:override-rhythm", kind="group", title="场所覆盖",
                                   rhythm=Rhythm(window_s=3, max_wait_s=7)))
    custom = await accept(ctx, "override-rhythm")
    detail = ctx.switchboard.batch_rhythm(ctx.store.batches.require(custom.bat_id))
    assert (detail["window_s"], detail["max_wait_s"]) == (3, 7)


async def test_reply_to_assistant_closes_group_batch_without_mention(ctx, tmp_path):
    ctx.config.current.routing.group_rhythm = Rhythm(window_s=15, max_wait_s=40)
    room = "reply-fast"
    assistant = await accept(ctx, room, self_echo=True)
    first = await accept(ctx, room)
    peer_reply = await accept(ctx, room, reply_to=first.id)
    assert peer_reply.bat_id == first.bat_id
    echo = await accept(ctx, room, self_echo=True, reply_to=assistant.id)
    assert echo.disposition == "ignored"
    assert ctx.store.batches.require(first.bat_id).status == "open"

    reply = await accept(ctx, room, reply_to=assistant.id)
    assert not reply.mentions_assistant and reply.bat_id != first.bat_id
    prior = ctx.store.batches.require(first.bat_id)
    immediate = ctx.store.batches.require(reply.bat_id)
    assert prior.close_reason == immediate.close_reason == "single"
    assert prior.event_ids == [first.id, peer_reply.id]
    assert immediate.status == "closed" and immediate.event_ids == [reply.id]

    mock_effects(ctx)
    ctx.store.places.put(PlaceCard(place_key=immediate.place_key, title="测试群", kind="group", speak_policy="authorized"))
    fixture = tmp_path / "playful.yaml"
    fixture.write_text("rules:\n  - {question: mention_intent, categories: [chat], choice: playful, confidence: 0.95}\n",
                       encoding="utf-8")
    ctx.config.current.judges.fixture = str(fixture)
    routed = await pump(ctx, immediate)
    assert routed.tags.to_assistant and routed.tags.route.reason == GROUP_PLAYFUL
    delivery, = ctx.store.deliveries.list(trace_id=immediate.id)
    assert (delivery.expect, delivery.reply_place) == ("reply", immediate.place_key)
