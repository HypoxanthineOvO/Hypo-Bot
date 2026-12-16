"""All deliveries stay in the test database and the in-memory adapter."""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from hypo_agent import followup
from hypo_agent.duty import availability
from hypo_agent.proactive.state import State
from hypo_agent.runtime.context_inject import current_owner_state, with_delivery_facts
from hypo_agent.schema import (Account, ActionScore, AgentError, Content, Delivery, Event, FileRef, FollowUp, Label,
                               NodeCard, Person, PersonProfile, Place, PlaceCard, RawEvent, Sender, SendRequest,
                               ToolInvocation, new_id)
from hypo_agent.shared.paired_places import paired_channel, paired_direct_assistant_place, stand_in_pairs
from hypo_agent.switchboard.routing import route
from hypo_agent.switchboard.state import initial_tags

SOURCE = "sim_wechat_owner:peer"
TARGET = "sim_wechat:peer"


@pytest.fixture
def peer(ctx, monkeypatch):
    cfg = ctx.config.current
    cfg.routing.stand_in.enabled = True
    cfg.routing.followup.route_to_director = True
    channels = {ch.id: ch for ch in cfg.channels.channels}
    channels["sim_wechat_owner"].paired_with = "sim_wechat"
    person = Person(id=new_id("ps"), name="测试联系人", confirmed_by_owner=True,
        accounts=[Account(channel_id="sim_wechat_owner", account="peer")],
        profile=PersonProfile(relationship="家人", aliases=["测试别名"]))
    ctx.store.persons.put(person)
    for key in (SOURCE, TARGET):
        ctx.store.places.put(PlaceCard(place_key=key, title="私聊", kind="direct", peer_person_id=person.id))

    async def submit(note):
        note.status, note.submitted_at = "submitted", ctx.now()
        ctx.store.deliveries.put(note)
    monkeypatch.setattr(ctx.runtime, "deliver", AsyncMock(side_effect=submit))
    return person


async def message(ctx, *, channel="sim_wechat_owner", account="peer", place="peer", text="有点难过",
                  from_self=False, lag=0, passive=False):
    raw = RawEvent(dedup_key=f"{channel}:{new_id('evt')}", occurred_at=ctx.now() - timedelta(seconds=lag),
        seen_from="owner" if channel == "sim_wechat_owner" else "assistant", from_self=from_self,
        place=Place(id=place, kind="direct", title="私聊"), sender=Sender(account=account, display_name="测试"),
        content=[Content(type="text", text=text)], passive_system=passive)
    return (await ctx.inbox.accept(channel, [raw]))[0]


async def call(ctx, note, name, **args):
    return await ctx.tools.invoke(note.node_id, ToolInvocation(dlv_id=note.id, tool_call_id=new_id("evt"),
        name=name, arguments=args))


async def delegate(ctx, action="set", *, actor="owner", kind="director", **args):
    event = (await message(ctx, channel="console", account="console-owner", place="owner", text="代接")
             if actor == "owner" else await message(ctx))
    node = ctx.nodes.director()
    if kind != "director":
        node = NodeCard(id=new_id("nd"), kind=kind, name="测试节点", scope="测试")
        ctx.store.nodes.put(node)
    note = Delivery(id=new_id("dlv"), trace_id=event.bat_id, node_id=node.id, events=[event],
                    expect="reply", status="submitted", reply_place=ctx.inbox.event_place(event))
    ctx.store.deliveries.put(note)
    return await call(ctx, note, "owner.delegation", action=action, **args)


async def test_delegation(ctx, peer):
    result = await delegate(ctx, reason="飞行", duration_minutes=10, target_names=["测试别名"], instructions="安慰")
    window = result["delegation"]
    assert result["active"] and result["target_names"] == [peer.name]
    assert result["ready"] and result["warnings"] == []
    assert window["target_person_ids"] == [peer.id] and window["instructions"] == "安慰"
    assert datetime.fromisoformat(window["until"]).tzinfo
    assert (await delegate(ctx, "get"))["delegation"] == window
    with pytest.raises(AgentError):
        await delegate(ctx, reason="开会", duration_minutes=2, target_names=["未登记"])
    assert (await delegate(ctx, "get"))["delegation"] == window
    ctx.clock_offset_s += 601
    assert not (await delegate(ctx, "get"))["active"]
    await delegate(ctx, reason="开会", until=(ctx.now() + timedelta(minutes=30)).isoformat(), mode="soft_busy")
    assert ctx.gate.owner_availability()["state"] == "soft_busy"
    assert not (await delegate(ctx, "clear"))["active"]
    assert ctx.gate.owner_availability()["state"] == "available"


@pytest.mark.parametrize("actor,kind", [("owner", "manager"), ("owner", "chat"), ("other", "director")])
async def test_forbidden(ctx, peer, actor, kind):
    with pytest.raises(AgentError) as exc:
        await delegate(ctx, actor=actor, kind=kind, duration_minutes=20, reason="离线")
    assert exc.value.error.code == "forbidden"
    assert ctx.gate.owner_availability()["source"] == "default"


def home(ctx, transition):
    ctx.store.events.put(Event(id=new_id("evt"), kind="message", channel_id="ops",
        dedup_key=f"ops:home:{transition}:test", place=Place(id="home", title="家居", kind="direct"),
        bat_id=new_id("bat"), occurred_at=ctx.now(), received_at=ctx.now()))


async def test_availability_precedence_cache_and_legacy(ctx, peer, monkeypatch, tmp_path):
    now = ctx.now()
    ctx.gate.meta_put("owner_state", dict(mode="meeting", focus="讨论", updated_at=now.isoformat()))
    assert ctx.gate.owner_availability()["source"] == "owner_state"
    State(tmp_path / "pulse.db").save_owner_state(dict(mode="teaching", focus="课程", evidence=[]),
        updated_at=now, watermark=now, core_path=ctx.store.db_path)
    assert current_owner_state(ctx)["mode"] == "teaching"
    start = (now - timedelta(minutes=5)).astimezone(availability.SHANGHAI).replace(second=0, microsecond=0)
    rows = [dict(date=start.date().isoformat(), time=start.strftime("%H:%M"), id=str(i), title=title)
            for i, title in enumerate(("meeting", "Flight"))]
    loader = AsyncMock(return_value={"events": rows})
    monkeypatch.setattr(availability, "load_works_agenda", loader)
    await availability.refresh_agenda(ctx, now)
    await availability.refresh_agenda(ctx, now)
    status = ctx.gate.owner_availability()
    assert status["source"] == "schedule" and status["state"] == "hard_unavailable"
    assert datetime.fromisoformat(status["until"]) == start + timedelta(minutes=150)
    loader.assert_awaited_once()
    home(ctx, "sleep_start")
    assert ctx.gate.owner_availability()["source"] == "sleep"
    await delegate(ctx, reason="会议", duration_minutes=1, mode="soft_busy")
    assert ctx.gate.owner_availability()["state"] == "soft_busy"
    ctx.clock_offset_s += 301
    home(ctx, "wake_up")
    loader.return_value = {"events": rows[:1]}
    await availability.refresh_agenda(ctx, ctx.now())
    status = ctx.gate.owner_availability()
    assert status["source"] == "schedule" and status["state"] == "soft_busy"
    assert datetime.fromisoformat(status["until"]) == start + timedelta(hours=1)
    ctx.clock_offset_s += 301
    loader.side_effect = OSError("offline")
    await availability.refresh_agenda(ctx, ctx.now())
    await availability.refresh_agenda(ctx, ctx.now())
    assert loader.await_count == 3 and ctx.gate.owner_availability()["source"] == "owner_state"
    ctx.clock_offset_s += 4 * 3600
    assert ctx.gate.owner_availability()["state"] == "available"


async def test_paired_place(ctx, peer, adapter_mock):
    def resolve():
        return paired_direct_assistant_place(ctx, SOURCE, person=peer)

    assert resolve() == TARGET
    target = ctx.store.places.require(TARGET)
    target.kind = "group"
    ctx.store.places.put(target)
    peer.accounts.append(Account(channel_id="sim_wechat", account="other"))
    ctx.store.persons.put(peer)
    assert resolve() is None
    ctx.store.places.put(PlaceCard(place_key="sim_wechat:other", title="助手私聊", kind="direct"))
    assert resolve() == "sim_wechat:other"
    assistant = next(c for c in ctx.config.current.channels.channels if c.id == "sim_wechat")
    assistant.kind = "real"
    assert resolve() is None and not adapter_mock.requests
    await ctx.outbound.adapter_capabilities(assistant)
    assert resolve() == "sim_wechat:other"
    assistant.enabled = False
    assert resolve() is None


def prepare(ctx, event, category="chat", needs=0.1, timer=False):
    batch = ctx.store.batches.require(event.bat_id)
    batch.tags = initial_tags(ctx, event)
    batch.tags.matter.category, batch.tags.matter.needs_action = category, needs
    if timer:
        batch.tags.actions["follow_up"] = ActionScore(probability=.9, threshold=.8, met=True, suggested=True)
    ctx.store.batches.put(batch)
    if timer:
        followup.consider(ctx, batch, [event], ctx.config.current)
    return batch


async def dispatch(ctx, event, **options):
    batch = prepare(ctx, event, **options)
    await route(ctx, batch, [event], ctx.config.current)
    return next((d for d in ctx.store.deliveries.list(trace_id=batch.id) if (d.facts or {}).get("stand_in")), None)


async def test_chat_takeover_and_reset(ctx, peer):
    chat = NodeCard(id=new_id("nd"), kind="chat", name="专属节点", scope="私聊", places=[TARGET])
    ctx.store.nodes.put(chat)
    home(ctx, "sleep_start")
    event = await message(ctx)
    note = await dispatch(ctx, event, timer=True)
    assert note.node_id == chat.id and note.reply_place == TARGET and note.expect == "note"
    assert note.facts["stand_in"]["mode"] == "immediate" and note.facts["stand_in"]["tier"] == "intimate"
    item = followup.get(ctx, event.bat_id)
    assert item.status == "waiting" and item.stand_in_status == "pending" and item.stand_in_dlv_id == note.id
    ctx.config.current.runtime.delivery_facts_max_chars = 256
    wire = with_delivery_facts(ctx, chat, note).facts
    assert wire["stand_in"] == note.facts["stand_in"] and wire["owner_availability"]["source"] == "sleep"
    ctx.clock_offset_s += 2
    assert not await dispatch(ctx, await message(ctx))
    await message(ctx, channel="sim_wechat")
    ctx.clock_offset_s += 2
    assert await dispatch(ctx, await message(ctx))
    ctx.clock_offset_s += 2
    await message(ctx, account="owner-wx", from_self=True)
    ctx.clock_offset_s += 2
    assert not await dispatch(ctx, await message(ctx))
    ctx.clock_offset_s += ctx.config.current.routing.stand_in.owner_recent_in_place_grace_s
    assert await dispatch(ctx, await message(ctx))
    home(ctx, "wake_up")
    assert with_delivery_facts(ctx, chat, note).facts["owner_availability"]["state"] == "available"


@pytest.mark.parametrize("confirmed,category,score,expected", [
    (True, "chat", .2, False), (True, "question", .1, True), (True, "task", .2, True),
    (True, "chat", .8, True), (False, "question", .95, False)])
async def test_familiar_and_unconfirmed(ctx, peer, confirmed, category, score, expected):
    peer.profile.relationship = "同事"
    peer.confirmed_by_owner = confirmed
    ctx.store.persons.put(peer)
    home(ctx, "sleep_start")
    note = await dispatch(ctx, await message(ctx), category=category, needs=score)
    assert bool(note) == expected
    if note:
        assert note.facts["stand_in"]["tier"] == "familiar"


async def test_targeted_and_exclusions(ctx, peer):
    peer.profile = None
    ctx.store.persons.put(peer)
    await delegate(ctx, reason="开会", duration_minutes=30, mode="soft_busy", target_person_ids=[peer.id])
    assert not await dispatch(ctx, await message(ctx, lag=180))
    assert not await dispatch(ctx, await message(ctx, passive=True))
    event = await message(ctx)
    ctx.clock_offset_s += 1
    await message(ctx, account="owner-wx", from_self=True)
    assert not await dispatch(ctx, event)
    ctx.clock_offset_s += 1
    assert not await dispatch(ctx, await message(ctx))
    ctx.clock_offset_s += ctx.config.current.routing.stand_in.owner_recent_in_place_grace_s
    assert await dispatch(ctx, await message(ctx))


async def preview(ctx, *, send=True):
    event = await message(ctx)
    prepare(ctx, event, timer=True)
    item = followup.get(ctx, event.bat_id)
    legacy = item.model_dump(exclude={"stand_in_due_at", "stand_in_status", "stand_in_dlv_id"})
    assert FollowUp.model_validate(legacy).stand_in_status is None
    ctx.clock_offset_s += item.timeout_s + 1
    before = ctx.now()
    await followup.run(ctx)
    item = followup.get(ctx, item.bat_id)
    assert item.stand_in_status == "previewed" and item.stand_in_due_at >= before + timedelta(seconds=300)
    note = ctx.store.deliveries.require(item.dlv_id)
    info = note.facts["stand_in_candidate"]
    assert info["preview_grace_minutes"] == 5 and info["target_place"] == TARGET
    if send:
        await call(ctx, note, "outbox.send", kind="notify_owner", target={"owner_tier": "important"},
                   content=[{"type": "text", "text": "请查看这条消息"}])
        await ctx.gate.drain_background()
        item = followup.get(ctx, item.bat_id)
        notice = ctx.store.sends.require(item.snd_id)
        assert notice.status == "sent" and "别管" in notice.content[-1].text
    note.status = "finished"
    ctx.store.deliveries.put(note)
    await followup.run(ctx)
    return followup.get(ctx, item.bat_id)


@pytest.mark.parametrize("stop", ["reply", "dismiss", "silence", "stale", "disabled", "lost_target", "peer", None])
async def test_preview_then_decide(ctx, peer, stop):
    if stop != "reply":
        await delegate(ctx, reason="开会", duration_minutes=60, mode="soft_busy")
    item = await preview(ctx, send=stop != "silence")
    ctx.clock_offset_s += 10
    if stop == "reply":
        await message(ctx, account="owner-wx", from_self=True)
    elif stop == "dismiss":
        await message(ctx, channel="console", account="console-owner", place="owner", text="别管")
    elif stop == "disabled":
        ctx.config.current.routing.stand_in.enabled = False
    elif stop == "lost_target":
        target = ctx.store.places.require(TARGET)
        target.peer_person_id = "other"
        ctx.store.places.put(target)
    elif stop == "peer":
        await message(ctx, channel="sim_wechat")
    await followup.run(ctx)
    ctx.clock_offset_s += 610 if stop == "stale" else 300
    await followup.run(ctx)
    await followup.run(ctx)
    item = followup.get(ctx, item.bat_id)
    if stop:
        assert item.stand_in_status == "cancelled" and not item.stand_in_dlv_id
        assert ctx.runtime.deliver.await_count == 1
    else:
        assert item.stand_in_status == "triggered" and ctx.runtime.deliver.await_count == 2
        note = ctx.store.deliveries.require(item.stand_in_dlv_id)
        assert note.expect == "note" and note.reply_place == TARGET
        assert note.facts["type"] == "stand_in_due" and note.facts["recent_messages"]
        assert note.facts["stand_in"]["mode"] == "after_reminder"


async def test_default_disabled_does_not_fetch_or_route(ctx, peer, monkeypatch):
    from hypo_agent.config.models import StandInConfig

    ctx.config.current.routing.stand_in = StandInConfig()
    loader = AsyncMock()
    monkeypatch.setattr(availability, "load_works_agenda", loader)
    await availability.refresh_agenda(ctx, ctx.now())
    loader.assert_not_awaited()
    home(ctx, "sleep_start")
    assert not await dispatch(ctx, await message(ctx))
    with pytest.raises(AgentError):
        await delegate(ctx, reason="托管", duration_minutes=5)


async def test_verified_trust_and_scoped_delegation(ctx, peer):
    cfg = ctx.config.current
    cfg.routing.stand_in.familiar_allow_confirmed = False
    peer.profile = None
    ctx.store.persons.put(peer)
    home(ctx, "sleep_start")
    assert not await dispatch(ctx, await message(ctx), category="question")
    cfg.gate.trusted_requesters = [peer.id]
    other = Person(id=new_id("ps"), name="另一位联系人", confirmed_by_owner=True)
    ctx.store.persons.put(other)
    await delegate(ctx, reason="托管", duration_minutes=30, target_person_ids=[other.id])
    assert not await dispatch(ctx, await message(ctx), category="question")
    await delegate(ctx, "clear")
    note = await dispatch(ctx, await message(ctx), category="question")
    assert note.facts["stand_in"]["tier"] == "familiar"


async def test_preview_cancelled_by_owner_on_assistant_account(ctx, peer):
    item = await preview(ctx)
    ctx.clock_offset_s += 2
    await message(ctx, channel="sim_wechat", place="owner-direct", account="owner-wx", text="别管")
    await followup.run(ctx)
    assert followup.get(ctx, item.bat_id).stand_in_status == "cancelled"
    ctx.clock_offset_s += 310
    await followup.run(ctx)
    assert ctx.runtime.deliver.await_count == 1


@pytest.mark.parametrize("changed", ["clear", "wrong_place", "replied", None])
async def test_dispatch_revalidates_before_send(ctx, peer, adapter_mock, changed):
    ctx.store.nodes.put(NodeCard(id=new_id("nd"), kind="chat", name="聊天节点", scope="私聊", places=[TARGET]))
    await delegate(ctx, reason="离线", duration_minutes=15)
    event = await message(ctx)
    note = await dispatch(ctx, event)
    if changed == "clear":
        await delegate(ctx, "clear")
    if changed == "replied":
        await message(ctx, account="owner-wx", from_self=True)
    target = SOURCE if changed == "wrong_place" else TARGET
    send = call(ctx, note, "outbox.send", target={"place": target},
                content=[{"type": "text", "text": "我是助手，可以先帮你看看。"}])
    if changed:
        with pytest.raises(AgentError) as exc:
            await send
        assert exc.value.error.code == "forbidden"
        assert not adapter_mock.sent
    else:
        await send
        await ctx.gate.drain_background()
        assert len(adapter_mock.sent) == 1
        assert next(iter(adapter_mock.sent.values()))[0].place_id == "peer"


async def test_preview_skips_recent_owner_and_rejects_unknown_account(ctx, peer):
    ctx.config.current.routing.stand_in.owner_recent_in_place_grace_s = 2000
    await message(ctx, account="owner-wx", from_self=True)
    ctx.clock_offset_s += 1
    batch = prepare(ctx, await message(ctx), timer=True)
    ctx.clock_offset_s += followup.get(ctx, batch.id).timeout_s + 1
    await followup.run(ctx)
    item = followup.get(ctx, batch.id)
    assert item.stand_in_status is None and item.dlv_id
    home(ctx, "sleep_start")
    unknown = await message(ctx, account="unregistered", place="unregistered")
    ctx.store.places.put(PlaceCard(place_key="sim_wechat:unregistered", title="未知私聊", kind="direct"))
    assert not await dispatch(ctx, unknown, category="question", needs=.95)


async def test_inbox_to_stand_in_without_action_score(ctx, peer, adapter_mock):
    from hypo_agent.switchboard.processing import pipeline

    home(ctx, "sleep_start")
    event = await message(ctx, text="今天有点失落")
    batch = ctx.store.batches.require(event.bat_id)
    if batch.status == "open":
        ctx.switchboard.close(batch, "window")
        batch = ctx.store.batches.require(event.bat_id)
    await pipeline(ctx, batch)
    assert batch.tags.route.reason_code == "stand_in"
    note = ctx.store.deliveries.list(trace_id=batch.id)[0]
    assert note.reply_place == TARGET and not adapter_mock.sent
    assert not any(request.url.path.endswith("capabilities") for request in adapter_mock.requests)


async def test_director_still_needs_existing_label_approval(ctx, peer):
    home(ctx, "sleep_start")
    note = await dispatch(ctx, await message(ctx))
    assert note.node_id == ctx.nodes.director().id
    result = await call(ctx, note, "outbox.send", target={"place": TARGET},
                        content=[{"type": "text", "text": "我是助手，可以先帮你看看。"}])
    assert result["status"] == "waiting_ask"


@pytest.mark.parametrize("source", ["sleep", "delegation", "targeted"])
async def test_active_owner_never_gets_interrupted(ctx, peer, source):
    cfg = ctx.config.current.routing.stand_in
    cfg.owner_recent_in_place_grace_s = 60
    if source == "sleep":
        home(ctx, "sleep_start")
    else:
        await delegate(ctx, reason="离线", duration_minutes=20,
                       target_person_ids=[peer.id] if source == "targeted" else [])
    await message(ctx, from_self=True, account="owner-wx")
    ctx.clock_offset_s += 55
    assert not await dispatch(ctx, await message(ctx), category="question", needs=.95)
    ctx.clock_offset_s += 6
    assert await dispatch(ctx, await message(ctx))


async def test_night_alone_needs_preview_and_sleep_allows_immediate(ctx, peer):
    night = ctx.config.current.gate.night_autonomous
    hour = ctx.now().astimezone(ctx.timezone()).hour
    night.start_hour, night.start_minute = (hour - 1) % 24, 0
    night.end_hour, night.end_minute = (hour + 2) % 24, 0
    night.enabled = True
    assert ctx.gate.owner_availability()["state"] == "soft_busy"
    assert not await dispatch(ctx, await message(ctx))
    home(ctx, "sleep_start")
    assert ctx.gate.owner_availability()["state"] == "hard_unavailable"
    assert await dispatch(ctx, await message(ctx))


@pytest.mark.parametrize("pairs", [
    {"sim_wechat_owner": "sim_wechat"}, {"sim_wechat": "sim_wechat_owner"},
    {"sim_wechat_owner": "sim_wechat", "sim_wechat": "sim_wechat_owner"},
])
async def test_private_pairing_only_and_background_warmup(ctx, peer, pairs, monkeypatch, adapter_mock):
    cfg = ctx.config.current
    channels = {c.id: c for c in cfg.channels.channels}
    channels["sim_wechat_owner"].paired_with = None
    channels["sim_wechat"].kind = "real"
    cfg.routing.stand_in.channel_pairs = pairs
    assert not cfg.channels.pairings() and paired_channel(ctx, "sim_wechat_owner", "assistant") is None
    result = await delegate(ctx, reason="托管", duration_minutes=5, target_person_ids=[peer.id])
    assert result["active"] and not result["ready"] and result["warnings"]
    assert not adapter_mock.requests
    monkeypatch.setattr(availability, "load_works_agenda", AsyncMock(return_value={"events": []}))
    await availability.refresh_availability(ctx, ctx.now())
    assert len(adapter_mock.requests) == 1
    assert paired_direct_assistant_place(ctx, SOURCE, person=peer) == TARGET
    assert (await delegate(ctx, "get"))["ready"]
    assert await dispatch(ctx, await message(ctx))


async def test_delegation_partial_readiness_and_invalid_pairs(ctx, peer):
    cfg = ctx.config.current
    cfg.routing.stand_in.channel_pairs = {"sim_wechat_owner": "sim_qq"}
    assert stand_in_pairs(ctx)["sim_wechat_owner"].id == "sim_wechat"
    other = Person(id=new_id("ps"), name="待联系对象", confirmed_by_owner=True,
                   accounts=[Account(channel_id="sim_wechat_owner", account="second")])
    ctx.store.persons.put(other)
    ctx.store.places.put(PlaceCard(place_key="sim_wechat_owner:second", kind="direct", title="私聊"))
    result = await delegate(ctx, reason="离线", duration_minutes=10, target_person_ids=[peer.id, other.id])
    assert result["active"] and not result["ready"] and len(result["warnings"]) == 1
    assert other.name in result["warnings"][0] and peer.name not in result["warnings"][0]
    ctx.store.places.put(PlaceCard(place_key="sim_wechat:second", kind="direct", title="私聊"))
    assert (await delegate(ctx, "get"))["ready"]
    owner = next(c for c in cfg.channels.channels if c.id == "sim_wechat_owner")
    owner.paired_with = None
    for pairs in ({}, {"sim_qq": "sim_wechat"}, {"sim_wechat_owner": "missing"},
                  {"sim_wechat_owner": "sim_qq", "sim_wechat": "sim_wechat_owner"}):
        cfg.routing.stand_in.channel_pairs = pairs
        assert not stand_in_pairs(ctx)
        result = await delegate(ctx, reason="离线", duration_minutes=10)
        assert not result["ready"] and result["warnings"]


async def test_source_history_for_immediate_chat(ctx, peer):
    chat = NodeCard(id=new_id("nd"), kind="chat", name="聊天节点", scope="私聊", places=[TARGET])
    ctx.store.nodes.put(chat)
    await delegate(ctx, reason="离线", duration_minutes=5)
    for i in range(10):
        await message(ctx, text=f"问题补充 {i}")
    await message(ctx, place="unrelated", text="其他会话")
    note = await dispatch(ctx, await message(ctx))
    assert note.node_id == chat.id
    facts = with_delivery_facts(ctx, chat, note).facts
    assert [row["text"] for row in facts["recent_messages"]] == [f"问题补充 {i}" for i in range(2, 10)]
    assert "自然承接" in facts["stand_in"]["guidance"]
    ctx.config.current.runtime.delivery_facts_max_chars = 256
    compact = with_delivery_facts(ctx, chat, note).facts
    assert compact["stand_in"] == facts["stand_in"] and not compact["recent_messages"]


@pytest.mark.parametrize("status", ["finished", "failed", "cancelled"])
async def test_silent_immediate_restores_regular_followup(ctx, peer, status):
    await delegate(ctx, reason="飞行", duration_minutes=60)
    event = await message(ctx)
    note = await dispatch(ctx, event, timer=True)
    item = followup.get(ctx, event.bat_id)
    ctx.clock_offset_s += item.timeout_s + 1
    await followup.run(ctx)
    assert followup.get(ctx, item.bat_id).stand_in_status == "pending"
    assert ctx.runtime.deliver.await_count == 1
    note.status = status
    ctx.store.deliveries.put(note)
    await followup.run(ctx)
    restored = followup.get(ctx, item.bat_id)
    assert restored.stand_in_status == "cancelled" and restored.status == "waiting"
    assert restored.dlv_id and restored.stand_in_dlv_id == note.id
    notice = ctx.store.deliveries.require(restored.dlv_id)
    assert notice.facts["type"] == "followup_due" and "stand_in_candidate" not in notice.facts


@pytest.mark.parametrize("outcome", ["sent", "dry_run", "owner_reply"])
async def test_pending_followup_requires_actual_reply(ctx, peer, outcome):
    ctx.store.nodes.put(NodeCard(id=new_id("nd"), kind="chat", name="聊天节点", scope="私聊", places=[TARGET]))
    await delegate(ctx, reason="离线", duration_minutes=60)
    event = await message(ctx)
    note = await dispatch(ctx, event, timer=True)
    if outcome == "owner_reply":
        await message(ctx, account="owner-wx", from_self=True)
    else:
        ctx.config.current.gate.dry_run = outcome == "dry_run"
        await call(ctx, note, "outbox.send", target={"place": TARGET},
                   content=[{"type": "text", "text": "我是助手，可以先帮忙。"}])
        await ctx.gate.drain_background()
        assert ctx.store.sends.list(dlv_id=note.id)[0].status == outcome
        note.status = "finished"
        ctx.store.deliveries.put(note)
    await followup.run(ctx)
    item = followup.get(ctx, event.bat_id)
    if outcome == "sent":
        assert item.status == "cancelled" and item.stop_reason == "assistant_replied"
        assert item.stand_in_status == "triggered"
    elif outcome == "owner_reply":
        assert item.status == "replied" and item.stand_in_status == "cancelled"
    else:
        assert item.status == "waiting" and item.stand_in_status == "cancelled"


async def test_soft_intimate_creates_timer_without_judge_and_reaches_preview(ctx, peer):
    await delegate(ctx, reason="开会", mode="soft_busy", duration_minutes=60)
    event = await message(ctx)
    batch = prepare(ctx, event)
    item = followup.consider(ctx, batch, [event], ctx.config.current)
    assert item.triggers == ["stand_in"]
    await route(ctx, batch, [event], ctx.config.current)
    assert batch.tags.route.action == "record_only" and not ctx.runtime.deliver.await_count
    ctx.clock_offset_s += item.timeout_s + 1
    await followup.run(ctx)
    item = followup.get(ctx, batch.id)
    assert item.stand_in_status == "previewed"
    notice = ctx.store.deliveries.require(item.dlv_id)
    assert notice.facts["stand_in_candidate"]["tier"] == "intimate"


@pytest.mark.parametrize("exclude", ["missing", "familiar", "backfill", "available", "active"])
async def test_soft_timer_exclusions(ctx, peer, exclude):
    if exclude != "available":
        await delegate(ctx, reason="开会", mode="soft_busy", duration_minutes=60)
    if exclude == "missing":
        ctx.store.places.put(PlaceCard(place_key=TARGET, kind="group", title="不可用"))
    elif exclude == "familiar":
        peer.profile = None
        ctx.store.persons.put(peer)
    elif exclude == "active":
        await message(ctx, account="owner-wx", from_self=True)
    event = await message(ctx, lag=180 if exclude == "backfill" else 0)
    assert not followup.consider(ctx, prepare(ctx, event), [event], ctx.config.current)


def test_excluded_schedule_titles_do_not_set_availability(ctx, peer):
    cfg = ctx.config.current.routing.stand_in
    titles = ["准备会议", "考试报名", "复习考试", "航班攻略", "飞机订票", "航班买票", "Flight", "开会"]
    agenda = {"events": [dict(date="2026-10-01", time="14:30", id=str(i), title=title)
                         for i, title in enumerate(titles)]}
    windows = availability._windows(agenda, cfg)
    assert [window["state"] for window in windows] == ["hard_unavailable", "soft_busy"]
    cfg.schedule_exclude_keywords.append("FLIGHT")
    assert [w["state"] for w in availability._windows(agenda, cfg)] == ["soft_busy"]


async def test_stand_in_history_omits_restricted_messages(ctx, peer):
    home(ctx, "sleep_start")
    await message(ctx, text="需要帮忙")
    private = await message(ctx, text="只限本人查看")
    ctx.store.files.put(FileRef(id=new_id("fil"), path="fixture.txt", name="fixture.txt", mime="text/plain",
                                size=1, origin=private.id, labels=[Label(info_class="money")]))
    await message(ctx, text="系统消息", passive=True)
    note = await dispatch(ctx, await message(ctx))
    assert [row["text"] for row in note.facts["recent_messages"]] == ["需要帮忙"]


async def test_late_receipt_before_reminder_still_closes_followup(ctx, peer):
    await delegate(ctx, reason="离线", duration_minutes=60)
    event = await message(ctx)
    note = await dispatch(ctx, event, timer=True)
    note.status = "finished"
    ctx.store.deliveries.put(note)
    send = SendRequest(id=new_id("snd"), trace_id=note.trace_id, dlv_id=note.id, from_node=note.node_id,
                       kind="say", target={"place": TARGET}, content=[{"type": "text", "text": "我是助手"}],
                       content_hash="fixture", status="sending")
    ctx.store.sends.put(send)
    await followup.run(ctx)
    item = followup.get(ctx, event.bat_id)
    assert item.status == "waiting"
    send.status = "sent"
    ctx.store.sends.put(send)
    ctx.clock_offset_s += item.timeout_s + 1
    await followup.run(ctx)
    assert followup.get(ctx, event.bat_id).stop_reason == "assistant_replied"
    assert ctx.runtime.deliver.await_count == 1
