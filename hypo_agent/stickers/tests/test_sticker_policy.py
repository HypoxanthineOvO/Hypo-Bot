import asyncio
import json
from pathlib import Path

import httpx
import pytest
import yaml

from hypo_agent.schema import AgentError, PlaceCard, RawEvent
from hypo_agent.stickers.settings import StickerSettings
from hypo_agent.stickers.tests.test_stickers import LAB, FORMAL, add_places, add_stickers, delivery_in, saved, send, set_settings, tool


async def test_policy_layers_and_exclusive_partner(ctx):
    peer = "sim_wechat:friend"
    ctx.store.places.put(PlaceCard(place_key=peer, title="朋友", kind="direct", peer_person_id="person"))
    await ctx.inbox.accept("sim_wechat", [RawEvent(dedup_key="sim_wechat:membership", occurred_at=ctx.now(),
        seen_from="assistant", from_self=False, place={"id": "lab@chatroom", "kind": "group", "title": "群"},
        sender={"account": "friend", "display_name": "朋友"}, content=[{"type": "text", "text": "好"}])])
    settings = StickerSettings(circles={"vsp_lab": [LAB]}, policies={
        "dm": {"prompt_hint": "dm", "recent_window": 11},
        "group": {"prompt_hint": "group"},
        "circles": {"vsp_lab": {"prompt_hint": "lab"}, "friends": {"dm": {"prompt_hint": "friend"}},
                    "classmates": {"prompt_hint": "classmate"}, "partner": {"prompt_hint": "partner"}},
    })
    assert settings.for_place(ctx.store, peer).prompt_hint == "lab"
    settings.circles.update(friends=[peer], classmates=[peer])
    assert settings.for_place(ctx.store, peer).prompt_hint == "friend"
    settings.circles.update(partner=[peer])
    settings.exclusive_places = [peer]
    assert settings.for_place(ctx.store, peer).prompt_hint == "partner"
    settings.policies.peers = {"person": {"prompt_hint": "peer"}}
    assert settings.for_place(ctx.store, peer).prompt_hint == "peer"
    settings.policies.places = {peer: {"prompt_hint": "place", "max_stickers": 3}}
    actual = settings.for_place(ctx.store, peer)
    assert (actual.prompt_hint, actual.recent_window, actual.max_stickers) == ("place", 11, 3)
    assert settings.prompt_hint == ""
    add_stickers(ctx, saved("lab", ["vsp_lab"]), saved("common", ["global"]), saved("ours", ["partner"]))
    assert [s.id for s in ctx.stickers.screening(peer, settings)] == ["ours"]
    add_places(ctx)
    assert settings.for_place(ctx.store, FORMAL).prompt_hint == "group"
    with pytest.raises(AgentError, match="正式会话"):
        ctx.stickers.screening(FORMAL, settings)


@pytest.mark.parametrize("query", ["8条", "八条"])
async def test_pack_alias_does_not_match_unrelated_id(ctx, query):
    add_places(ctx)
    item = saved("cat", [LAB])
    item.pack_title = "呆猫八条"
    add_stickers(ctx, item, saved("other8", [LAB], literal="鱼条"))
    delivery = delivery_in(ctx, LAB)
    result = await tool(ctx, delivery, "capability.call", "search",
                        {"capability_id": "stickers.list", "args": {"query": query}})
    assert [s["id"] for s in result["data"]["stickers"]] == ["cat"]
    assert not ctx.gate.meta_get(f"sticker:turn:{delivery.trace_id}:{LAB}")


@pytest.mark.parametrize("order,limit,accept,expected", [
    ("before", 1, 1, ["laugh", "哈哈"]),
    ("after", 2, 1, ["哈哈", "laugh"]),
    ("before", 2, 2, ["laugh", "哈哈", "shocked"]),
    ("after", 3, 3, ["哈哈", "laugh", "shocked", "hug"]),
])
async def test_ordered_plan_on_wire(ctx, adapter_mock, monkeypatch, order, limit, accept, expected):
    add_places(ctx)
    ctx.config.current.judges.implementation = "decisions"
    ctx.config.current.gate.enforce_label_levels = False
    set_settings(ctx, decisions_key_env="STICKER_ORDER_TEST", decisions_endpoint="https://judge.test/decisions",
                 policies={"places": {LAB: {"allow_before_text": True, "max_stickers": limit,
                                           "prompt_hint": "积极接梗"}}})
    monkeypatch.setenv("STICKER_ORDER_TEST", "fixture")
    add_stickers(ctx, *(saved(key, [LAB], literal=note, usage_note=note)
                        for key, note in [("laugh", "笑"), ("same", "笑"), ("shocked", "震惊"), ("hug", "安慰")]))
    calls = []

    def respond(request):
        if request.url.host != "judge.test":
            return adapter_mock.handle(request)
        body = json.loads(request.content)
        questions = body["questions"]
        inputs = json.loads(body["input"])
        calls.append((questions, inputs))
        answers = {"should_send_sticker": {"type": "noul", "noul": .95 if len(calls) <= accept else .6}}
        for name in ("pick_sticker", "sticker_order"):
            if name in questions:
                choice = order if name == "sticker_order" else "sticker_0"
                answers[name] = {"type": "choice", "choice": choice, "confidence": 1,
                                 "probabilities": {k: int(k == choice) for k in questions[name]["criteria"]}}
        return httpx.Response(200, json={"answers": answers})

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    delivery = delivery_in(ctx, LAB)
    result = await send(ctx, delivery, "text", {"type": "text", "text": "哈哈"})
    assert result["status"] == "sent"
    await asyncio.gather(*ctx.stickers.auto_tasks.values())
    bodies = [body for body, _ in adapter_mock.sent.values()]
    assert [p.text or p.source.stickerId for body in bodies for p in body.content] == expected
    assert all(len({p.type for p in body.content}) == 1 for body in bodies)
    body, = [body for body in bodies if body.snd_id == result["snd_id"]]
    assert [p.type for p in body.content] == ["text"]
    assert len(calls) == limit
    assert calls[0][1]["style"] == "积极接梗"
    for i, (questions, inputs) in enumerate(calls[1:], 1):
        assert len(inputs["already_selected"]) == i
        assert "反差" in questions["should_send_sticker"]["instructions"]
        assert "笑" not in str(questions.get("pick_sticker", {}).get("criteria", {}))
    assert ctx.stickers.cadence(LAB)["recent_ids"] == [s for s in expected if s != "哈哈"]
    assert ctx.stickers.cadence(LAB)["last_sticker_seq"] == 1
    request = ctx.store.sends.require(result["snd_id"])
    caps = await ctx.outbound.adapter_capabilities(ctx.stickers.channel(LAB))
    plan = await ctx.stickers.inline_plan(request, LAB, caps, replay=True, remaining=1)
    from hypo_agent.outbound.payload import prepare
    assert plan is None
    assert prepare(ctx, request, LAB, caps, replay=True) == body
    assert len(calls) == limit


@pytest.mark.parametrize("mode", ["timeout", "exception", "serious"])
async def test_inline_fallback(ctx, adapter_mock, monkeypatch, mode):
    add_places(ctx)
    ctx.config.current.judges.implementation = "decisions"
    ctx.config.current.gate.enforce_label_levels = False
    set_settings(ctx, allow_before_text=True, decisions_timeout_s=.05)
    add_stickers(ctx, saved("cat", [LAB]))
    calls = []

    async def broken(*args, **kwargs):
        calls.append(True)
        if mode == "timeout":
            await asyncio.sleep(10)
        raise RuntimeError

    monkeypatch.setattr(ctx.stickers, "choose", broken)
    text = "生病了要去医院" if mode == "serious" else "哈哈"
    result = await asyncio.wait_for(send(ctx, delivery_in(ctx, LAB), "text", {"type": "text", "text": text}), 2)
    assert result["status"] == "sent"
    assert not ctx.stickers.auto_tasks
    (body, _), = adapter_mock.sent.values()
    assert [part.text for part in body.content] == [text]
    assert len(calls) == int(mode != "serious")


def test_example():
    settings = StickerSettings.model_validate(yaml.safe_load(Path("config/stickers.example.yaml").read_text()))
    assert settings.policies.circles["partner"].dm.max_stickers == 3


async def test_explicit_sticker_only_and_turn_limit(ctx, adapter_mock):
    add_places(ctx)
    ctx.config.current.gate.enforce_label_levels = False
    set_settings(ctx, policies={"group": {"max_stickers": 2}})
    add_stickers(ctx, *(saved(key, [LAB]) for key in ["one", "two", "three"]))
    delivery = delivery_in(ctx, LAB)
    images = [{"type": "sticker", "sticker_id": key} for key in ["one", "two", "three"]]
    assert (await send(ctx, delivery, "pair", *images[:2]))["status"] == "sent"
    assert (await send(ctx, delivery, "extra", images[2]))["status"] == "failed"
    assert [part.source.stickerId for body, _ in adapter_mock.sent.values()
            for part in body.content if part.type == "sticker"] == ["one", "two"]


async def test_recent_window_is_per_place(ctx, monkeypatch):
    from unittest.mock import AsyncMock
    add_places(ctx)
    settings = StickerSettings(policies={"places": {LAB: {"recent_window": 2}}})
    candidates = [saved(key, [LAB]) for key in ["a", "b", "c", "d"]]
    ctx.gate.meta_put(f"sticker:cadence:{LAB}", {"recent_ids": ["a", "b", "c"]})
    choose = AsyncMock(return_value=None)
    monkeypatch.setattr(ctx.stickers, "choose", choose)
    await ctx.stickers._select_for_send(LAB, settings.for_place(ctx.store, LAB), [], "哈哈", candidates,
                                        trace_id="bat_recent")
    assert [s.id for s in choose.await_args.args[0]] == ["a", "d"]


def test_thresholds_merge_and_wechat_perspectives(ctx):
    from pydantic import ValidationError

    add_places(ctx)
    pairs = {"sim_wechat": "sim_wechat_owner", "sim_wechat_owner": "sim_wechat"}
    opposite = LAB.replace("sim_wechat:", "sim_wechat_owner:")
    settings = StickerSettings(policies={
        "group": {"send_threshold": .4, "expressive_threshold": .5},
        "places": {opposite: {"send_threshold": .91, "combo_threshold": .62}},
    })
    effective = settings.for_place(ctx.store, LAB, pairs=pairs)
    assert effective.send_threshold == effective.expressive_threshold == .91
    assert effective.combo_threshold == .62
    assert settings.combo_threshold == .8
    with pytest.raises(ValidationError, match="expressive_threshold"):
        StickerSettings(policies={"dm": {"send_threshold": .9, "expressive_threshold": .7}})


@pytest.mark.parametrize("partner", [True, False])
async def test_either_private_setting_excludes_inherited_lab(ctx, partner):
    route = "sim_wechat:friend"
    ctx.store.places.put(PlaceCard(place_key=route, title="私聊", kind="direct"))
    await ctx.inbox.accept("sim_wechat", [RawEvent(dedup_key="sim_wechat:joined", occurred_at=ctx.now(),
        seen_from="assistant", from_self=False, place={"id": "lab@chatroom", "kind": "group", "title": "群"},
        sender={"account": "friend", "display_name": "朋友"}, content=[{"type": "text", "text": "好"}])])
    settings = StickerSettings(circles={"vsp_lab": [LAB], "partner": [route] if partner else []},
        exclusive_places=[] if partner else [route], policies={"circles": {"vsp_lab": {"max_stickers": 3}}})
    add_stickers(ctx, saved("lab", ["vsp_lab"]), saved("common", ["global"]), saved("ours", [route]))
    assert settings.for_place(ctx.store, route).max_stickers == 1
    assert [s.id for s in ctx.stickers.screening(route, settings)] == ["ours"]


async def test_explicit_text_and_sticker_ignores_auto_filter(ctx, adapter_mock):
    add_places(ctx)
    ctx.config.current.gate.enforce_label_levels = False
    add_stickers(ctx, saved("ours", ["global"]))
    parts = [{"type": "text", "text": "谢谢提醒，刚才那个报错没事了"}, {"type": "sticker", "sticker_id": "ours"}]
    assert (await send(ctx, delivery_in(ctx, LAB), "casual", *parts))["status"] == "sent"
    assert (await send(ctx, delivery_in(ctx, FORMAL), "formal", *parts))["status"] == "failed"
    assert [p.type for body, _ in adapter_mock.sent.values() if body.place_id == LAB.split(":")[1]
            for p in body.content] == ["text", "sticker"]


async def test_sticker_then_text_counts_one_turn_without_auto_task(ctx, adapter_mock, monkeypatch):
    from unittest.mock import Mock

    add_places(ctx)
    ctx.config.current.gate.enforce_label_levels = False
    ctx.config.current.judges.implementation = "decisions"
    add_stickers(ctx, saved("ours", [LAB]))
    start = Mock()
    monkeypatch.setattr(ctx.stickers, "_start_auto", start)
    delivery = delivery_in(ctx, LAB)
    assert (await send(ctx, delivery, "image", {"type": "sticker", "sticker_id": "ours"}))["status"] == "sent"
    assert (await send(ctx, delivery, "text", {"type": "text", "text": "哈哈"}))["status"] == "sent"
    state = ctx.stickers.cadence(LAB)
    assert state["reply_seq"] == state["last_sticker_seq"] == 1
    start.assert_not_called()


def inline_case(ctx, **options):
    add_places(ctx)
    ctx.config.current.gate.enforce_label_levels = False
    ctx.config.current.judges.implementation = "decisions"
    set_settings(ctx, allow_before_text=True, **options)
    add_stickers(ctx, saved("first", [LAB]), saved("second", [LAB], literal="吃惊"),
                 saved("third", [LAB], literal="欢呼"))


@pytest.mark.parametrize("failure", ["timeout", "exception", "partial"])
@pytest.mark.parametrize("position", ["before", "after"])
async def test_sticker_transport_failure_never_changes_text(ctx, adapter_mock, monkeypatch, position, failure):
    inline_case(ctx)
    monkeypatch.setattr("hypo_agent.outbound.engine.INLINE_STICKER_TIMEOUT_S", .12)
    monkeypatch.setattr("hypo_agent.outbound.engine.INLINE_STICKER_AFTER_TIMEOUT_S", .12)
    attempts = []

    async def choose(*args, order, **kwargs):
        order.append(position)
        return "first"

    async def respond(request):
        if request.method == "POST":
            data = json.loads(request.content)
            attempts.append(data)
            if data["content"][0]["type"] == "sticker":
                if failure == "timeout":
                    await asyncio.sleep(5)
                if failure == "partial":
                    return adapter_mock.error(409, "duplicate", "partial_failed")
                raise RuntimeError("cloud changed")
        return adapter_mock.handle(request)

    monkeypatch.setattr(ctx.stickers, "choose", choose)
    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    result = await asyncio.wait_for(send(ctx, delivery_in(ctx, LAB), "text", {"type": "text", "text": "哈哈"}), 2)
    assert result["status"] == "sent"
    await ctx.outbound.reconcile()
    assert len(attempts) == 2
    assert len({data["snd_id"] for data in attempts}) == 2
    assert [p["type"] for data in attempts if data["snd_id"] == result["snd_id"] for p in data["content"]] == ["text"]
    assert not ctx.stickers.cadence(LAB)["recent_ids"]
    child, = [r for r in ctx.store.sends.list() if r.origin_snd_id == result["snd_id"]]
    assert child.status == "failed"
    assert ctx.store.sends.require(result["snd_id"]).last_error is None


@pytest.mark.parametrize("fail_at,timeout", [(2, True), (3, False)])
async def test_extra_failure_keeps_previous_and_does_not_backoff(ctx, adapter_mock, monkeypatch, fail_at, timeout):
    inline_case(ctx, max_stickers=3, send_threshold=.4, combo_threshold=.62, decisions_timeout_s=.25)
    thresholds = []

    async def choose(candidates, *args, threshold, **kwargs):
        thresholds.append(threshold)
        if len(thresholds) == fail_at:
            if timeout:
                await asyncio.sleep(5)
            raise AgentError("unavailable", "临时异常")
        return candidates[0].id

    monkeypatch.setattr(ctx.stickers, "choose", choose)
    result = await send(ctx, delivery_in(ctx, LAB), "text", {"type": "text", "text": "哈哈"})
    assert result["status"] == "sent"
    assert thresholds == [.4] + [.62] * (fail_at - 1)
    assert ctx.stickers.cadence(LAB)["recent_ids"] == ["first", "second"][:fail_at - 1]
    assert ctx.stickers.decisions_retry_at == 0


@pytest.mark.parametrize("cooldown,spacing", [(120, 1), (0, 2)])
async def test_same_target_serializes_choice_and_post(ctx, adapter_mock, monkeypatch, cooldown, spacing):
    inline_case(ctx, cooldown_s=cooldown, messages_per_sticker=spacing)
    entered, release = asyncio.Event(), asyncio.Event()
    choices = []

    async def choose(candidates, draft, *args, order, **kwargs):
        choices.append(draft)
        order.append("before")
        entered.set()
        await release.wait()
        return "first"

    monkeypatch.setattr(ctx.stickers, "choose", choose)
    first = asyncio.create_task(send(ctx, delivery_in(ctx, LAB), "one", {"type": "text", "text": "第一句"}))
    await asyncio.wait_for(entered.wait(), 2)
    second = asyncio.create_task(send(ctx, delivery_in(ctx, LAB), "two", {"type": "text", "text": "第二句"}))
    await asyncio.sleep(.05)
    release.set()
    assert all(r["status"] == "sent" for r in await asyncio.gather(first, second))
    assert choices == ["第一句"]
    assert [p.text or p.source.stickerId for b, _ in adapter_mock.sent.values()
            for p in b.content] == ["first", "第一句", "第二句"]


async def test_replay_retries_only_pure_text_and_keeps_foreground_budget(ctx, adapter_mock, monkeypatch):
    from hypo_agent.outbound.engine import FOREGROUND_WAIT_S, foreground_wait

    inline_case(ctx)
    attempted = []
    ctx.config.current.runtime.retry_interval_s = .01

    async def choose(*args, order, **kwargs):
        order.append("before")
        return "first"

    def respond(request):
        if request.method == "POST":
            body = json.loads(request.content)
            attempted.append(body)
            if len(attempted) == 2:
                raise httpx.ReadTimeout("lost text receipt")
        return adapter_mock.handle(request)

    monkeypatch.setattr(ctx.stickers, "choose", choose)
    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    result = await send(ctx, delivery_in(ctx, LAB), "text", {"type": "text", "text": "哈哈"})
    assert result["status"] == "sent"
    assert [body["content"][0]["type"] for body in attempted] == ["sticker", "text", "text"]
    assert attempted[1] == attempted[2]
    parent = ctx.store.sends.require(result["snd_id"])
    assert foreground_wait(parent) == FOREGROUND_WAIT_S
    assert ctx.stickers.cadence(LAB)["recent_ids"] == ["first"]


def test_stand_in_channel_pairs_drive_sticker_isolation_and_circle_inheritance(ctx):
    from hypo_agent.config.models import Channel
    from hypo_agent.schema import Account, Person, PlaceCard
    from hypo_agent.stickers.catalog import FileSource, Sticker
    from hypo_agent.stickers.settings import StickerSettings, allowed, place_scopes

    ctx.config.current.channels.channels.extend([
        Channel(id="wx_obs", endpoint="http://127.0.0.1:9001/wx_obs", token="t1",
                seen_from="owner", self_account="wx_owner_id", platform="wechat", paired_with=None),
        Channel(id="wx_act", endpoint="http://127.0.0.1:9001/wx_act", token="t2",
                seen_from="assistant", self_account="wx_small_id", platform="wechat", paired_with=None,
                supports_stickers=True),
        Channel(id="qq_obs", endpoint="http://127.0.0.1:9002/qq_obs", token="t3",
                seen_from="owner", self_account="qq_owner_id", platform="qq", paired_with=None),
        Channel(id="qq_act", endpoint="http://127.0.0.1:9002/qq_act", token="t4",
                seen_from="assistant", self_account="qq_small_id", platform="qq", paired_with=None,
                supports_stickers=True),
    ])
    ctx.config.current.routing.stand_in.channel_pairs = {
        "wx_obs": "wx_act",
        "qq_obs": "qq_act",
    }
    pairs = ctx.stickers.pairs()
    assert pairs["wx_obs"] == "wx_act" and pairs["wx_act"] == "wx_obs"
    assert pairs["qq_obs"] == "qq_act" and pairs["qq_act"] == "qq_obs"

    # Exclusive partner place declared on owner view must isolate assistant view too.
    settings = StickerSettings(
        exclusive_places=["wx_obs:partner_wx", "qq_obs:partner_qq"],
        circles={"friends": ["wx_obs:grp_1"]},
    )
    wx_scopes = place_scopes("wx_act:partner_wx", settings, pairs=pairs)
    qq_scopes = place_scopes("qq_act:partner_qq", settings, pairs=pairs)
    global_sticker = Sticker(id="g1", source=FileSource(path="a.png"), creator="saved", literal="hi", usage_note="hi", scopes=["global"])
    assert not allowed(global_sticker, wx_scopes, settings, pairs=pairs)
    assert not allowed(global_sticker, qq_scopes, settings, pairs=pairs)

    # Circle inheritance across paired owner->assistant view without paired_with.
    ctx.store.persons.put(Person(id="ps_f", name="好友", accounts=[Account(channel_id="wx_act", account="u1")]))
    ctx.store.places.put(PlaceCard(place_key="wx_obs:grp_1", kind="group", title="朋友群",
                                   profile={"key_members": [{"person_id": "ps_f"}]}))
    ctx.store.places.put(PlaceCard(place_key="wx_act:u1", kind="direct", title="好友", peer_person_id="ps_f"))
    assert "friends" in ctx.stickers.send_scopes("wx_act:u1", settings)
