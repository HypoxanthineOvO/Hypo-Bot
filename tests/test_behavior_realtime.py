import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from hypo_agent.behavior import BehaviorHost, Fragment, PluginSpec, RouteVote
from hypo_agent.config.models import RoutingConfig
from hypo_agent.logging_setup import setup_logging
from hypo_agent.realtime import superseded
from hypo_agent.schema import AgentError, AskOwnerArgs, Delivery, JudgeResult, Label, RawEvent, ToolInvocation, new_id


async def receive(ctx, text, *, channel="sim_wechat", place="owner-direct", account="owner-wx",
                  group=False, mention=False):
    event, = await ctx.inbox.accept(channel, [RawEvent(
        dedup_key=f"{channel}:{new_id('evt')}", occurred_at=ctx.now(), seen_from="assistant", from_self=False,
        place={"id": place, "kind": "group" if group else "direct", "title": "测试场所"},
        sender={"account": account, "display_name": "测试发言人"}, mentions_assistant=mention, content=[{"type": "text", "text": text}])])
    batch = ctx.store.batches.require(event.bat_id)
    if batch.status == "open":
        ctx.switchboard.close(batch, "window")
    return ctx.store.batches.require(batch.id), event


async def send_text(ctx, delivery, text):
    return await ctx.tools.invoke(delivery.node_id, ToolInvocation(dlv_id=delivery.id, tool_call_id="answer",
        name="outbox.send", arguments={"target": {"place": delivery.reply_place},
                                      "content": [{"type": "text", "text": text}]}))


async def test_four_hooks_audit_and_fail_open_in_normal_pipeline(ctx, tmp_path, monkeypatch):
    seen = {}

    class Recorder:
        spec = PluginSpec(id="recorder", hooks=("on_message_received", "before_route_dispatch",
                                                "before_context_render", "after_message_sent"))

        async def on_message_received(self, view, config):
            seen["receive"] = view

        async def before_route_dispatch(self, view, config):
            seen["route"] = view
            return RouteVote(kind="suppress", reason_code="test", reason="测试抑制")

        async def before_context_render(self, view, config):
            seen["render"] = view
            return (Fragment(key="recorder", value="测试提示"),)

        async def after_message_sent(self, view, config):
            seen["sent"] = view

    class Broken:
        spec = PluginSpec(id="broken", priority=3, hooks=("before_route_dispatch", "before_context_render"))

        async def before_route_dispatch(self, view, config):
            await asyncio.sleep(2)

        async def before_context_render(self, view, config):
            raise RuntimeError("a private exception message")

    class BadConfig:
        spec = PluginSpec(id="bad_config", hooks=("before_route_dispatch",))

        async def before_route_dispatch(self, view, config):
            pytest.fail("坏配置插件不应执行")

    def settings(plugin_id, version):
        if plugin_id == "bad_config":
            raise ValueError("bad settings")
        return True

    host = ctx.behavior
    narrow = BehaviorHost(host.journal, settings, (Recorder(), Broken(), BadConfig()), timeout_s=.01)
    monkeypatch.setattr(host, "plugins", narrow.plugins)
    monkeypatch.setattr(host, "settings", narrow.settings)
    monkeypatch.setattr(host, "timeout_s", narrow.timeout_s)
    import logging
    root = logging.getLogger()
    before = set(root.handlers)
    previous_level = root.level
    settings = ctx.config.current.runtime.logging.model_copy(update={"level": "WARNING"})
    directory = setup_logging(tmp_path / "behavior", settings)
    try:
        batch, event = await receive(ctx, "在吗？")
        await ctx.switchboard.run_one(batch)
        delivery, = ctx.store.deliveries.list(trace_id=batch.id)
        await (ctx.runtime.workers.get(delivery.node_id) or ctx.runtime.lightweight[delivery.id])
        assert seen.keys() == {"receive", "route", "render", "sent"}
        assert seen["receive"].event_id == event.id and seen["route"].exempt_reasons == ("owner",)
        assert seen["sent"].channel_message_id
        assert json.loads(ctx.store.db.execute("SELECT value FROM meta WHERE key=?",
                           (f"behavior:render:{delivery.id}",)).fetchone()[0]) == {"recorder": "测试提示"}
        with pytest.raises(ValueError):
            seen["receive"].visible_text = "changed"
        rows = ctx.store.journal.list(trace_id=batch.id, module="behavior", limit=None)
        faults = {row.detail["reason_code"] for row in rows if row.outcome == "failed"}
        assert faults == {"ValueError", "RuntimeError", "timeout"}
        logs = (directory / "core.log").read_text()
        assert all(row.detail["invocation_id"] in logs for row in rows)
        assert "a private exception message" not in logs
    finally:
        for handler in set(root.handlers) - before:
            root.removeHandler(handler)
            handler.close()
        root.setLevel(previous_level)


async def test_emotion_retort_cold_apology_decay_and_protections(ctx, monkeypatch):
    place_key = "sim_qq:project-group"
    place = ctx.store.places.require(place_key)
    place.speak_policy = "authorized"
    ctx.store.places.put(place)
    ctx.config.current.features.emotion_demo = {
        "enabled": True, "groups": [place_key], "familiar_groups": [place_key], "retort_hint": "这梗先放一放。"}
    monkeypatch.setattr(ctx.runtime, "deliver", AsyncMock())
    original = ctx.judge.judge_many

    async def judged(ids, inputs):
        result = await original(ids, inputs)
        if "mention_intent" in ids:
            text = inputs["text"]
            choice = "troll_or_inject" if "挑衅" in text else "serious" if "GPU" in text else "playful"
            result["mention_intent"] = JudgeResult(choice=choice, confidence=.99, model="fixture")
        return result

    monkeypatch.setattr(ctx.judge, "judge_many", judged)

    async def turn(text, account="junior-qq"):
        ctx.clock_offset_s += 1
        batch, _ = await receive(ctx, text, channel="sim_qq", place="project-group", group=True,
                                 account=account, mention=True)
        await ctx.switchboard.run_one(batch)
        for delivery in ctx.store.deliveries.list(trace_id=batch.id):
            delivery.status = "finished"
            ctx.store.deliveries.put(delivery)
        return ctx.store.batches.require(batch.id)

    assert (await turn("挑衅一下")).tags.route.action == "record_only"
    retort = await turn("继续挑衅")
    assert retort.tags.route.reason_code == "emotion_retort"
    delivery, = ctx.store.deliveries.list(trace_id=retort.id)
    view = ctx.behavior.render_view(ctx.store.nodes.require(delivery.node_id), delivery)
    assert "这梗先放一放" in (await ctx.behavior.before_context_render(view))["emotion"]
    assert (await turn("第三次挑衅")).tags.route.reason_code == "emotion_cold_ignore"
    assert (await turn("GPU 进展怎么样？对不起。")).tags.route.action in ("direct", "director")
    assert ctx.behavior.mood(view.model_copy(update={"meta": view.meta.model_copy(update={"at": ctx.now()})}))[0] > 0

    await turn("挑衅新的话题")
    await turn("接着挑衅")
    await turn("又来挑衅")
    ctx.clock_offset_s += 1800
    decayed = view.model_copy(update={"meta": view.meta.model_copy(update={"at": ctx.now()})})
    assert ctx.behavior.mood(decayed)[0] == pytest.approx(-1.5, abs=.01)
    ctx.clock_offset_s += 6 * 3600
    assert ctx.behavior.mood(decayed.model_copy(update={"meta": decayed.meta.model_copy(update={"at": ctx.now()})}))[0] == 0

    person = ctx.store.person_by_account("sim_qq", "junior-qq")
    from hypo_agent.schema.cards import PersonProfile
    person.profile = PersonProfile(is_teacher=True)
    ctx.store.persons.put(person)
    assert (await turn("老师挑衅")).tags.route.action in ("direct", "director")
    assert (await turn("老师再挑衅")).tags.route.reason_code != "emotion_retort"
    assert (await turn("本人测试挑衅", "owner-qq")).tags.route.action == "director"


async def test_supersession_cancels_generation_and_merges_new_delivery(ctx, monkeypatch, adapter_mock):
    started = asyncio.Event()
    originals = []
    real_submit = ctx.runtime.submit

    async def submit(ref, delivery):
        originals.append(delivery)
        if len(originals) == 1:
            started.set()
            await asyncio.Future()
        await real_submit(ref, delivery)

    monkeypatch.setattr(ctx.runtime, "submit", submit)
    old, original = await receive(ctx, "帮我准备周四的开会通知。")
    await ctx.switchboard.run_one(old)
    await asyncio.wait_for(started.wait(), timeout=2)
    prior, = ctx.store.deliveries.list(trace_id=old.id)
    new, amendment = await receive(ctx, "改周五，先给草稿。")
    assert superseded(ctx, old.id)["batch"] == new.id
    with pytest.raises(AgentError) as failure:
        await send_text(ctx, prior, "周四开会。")
    assert failure.value.error.code == "forbidden"

    await ctx.switchboard.run_one(new)
    await asyncio.wait_for(ctx.runtime.supersession_task, timeout=3)
    updated, = ctx.store.deliveries.list(trace_id=new.id)
    await asyncio.wait_for(ctx.runtime.workers[updated.node_id], timeout=3)
    assert [event.id for event in originals[-1].events] == [original.id, amendment.id]
    assert ctx.store.deliveries.require(prior.id).status == "cancelled"
    assert ctx.store.batches.require(old.id).status == "done"
    assert not ctx.store.sends.list(trace_id=old.id)
    assert all(send.kind != "notify_owner" for send in ctx.store.sends.list(trace_id=new.id))


async def test_sent_reply_is_carried_only_for_same_speaker_and_recent_follow_up(ctx, monkeypatch):
    monkeypatch.setattr(ctx.runtime, "deliver", AsyncMock())
    old, _ = await receive(ctx, "帮我看看周四下午有没有空。")
    await ctx.switchboard.run_one(old)
    delivery, = ctx.store.deliveries.list(trace_id=old.id)
    delivery.status = "submitted"
    ctx.store.deliveries.put(delivery)
    confirmed = await send_text(ctx, delivery, "周四下午可以。")
    assert confirmed["status"] == "sent"

    ctx.clock_offset_s += 2
    new, event = await receive(ctx, "我说的是下周。")
    await ctx.switchboard.run_one(new)
    updated, = ctx.store.deliveries.list(trace_id=new.id)
    assert not superseded(ctx, old.id)
    assert updated.facts["prior_reply"] == {"snd_id": confirmed["snd_id"], "dlv_id": delivery.id,
        "evt_id": event.id, "text": "周四下午可以。", "relation": "same_speaker_follow_up"}

    unrelated, _ = await receive(ctx, "帮我看看另一件事。")
    await ctx.switchboard.run_one(unrelated)
    independent, = ctx.store.deliveries.list(trace_id=unrelated.id)
    assert "prior_reply" not in independent.facts

    ctx.clock_offset_s += 61
    late, _ = await receive(ctx, "我刚才说的是下周。")
    await ctx.switchboard.run_one(late)
    future, = ctx.store.deliveries.list(trace_id=late.id)
    assert "prior_reply" not in future.facts


@pytest.mark.parametrize("blocked", [False, True])
async def test_lightweight_reply_bypasses_long_director_queue_but_keeps_gate(ctx, monkeypatch, adapter_mock, blocked):
    original_invoke = ctx.tools.invoke

    async def invoke(node_id, invocation):
        if blocked:
            ctx.store.append_delivery_labels(invocation.dlv_id, [Label(info_class="readonly_private")])
        return await original_invoke(node_id, invocation)

    monkeypatch.setattr(ctx.tools, "invoke", invoke)
    judge = AsyncMock(side_effect=AssertionError("问候不需要判断器"))
    monkeypatch.setattr(ctx.judge, "judge_many", judge)
    director = ctx.nodes.director()
    ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=director.id,
        events=[], expect="task", status="submitted"))
    batch, event = await receive(ctx, "早呀！", place="peer-private", account="wx-peer")
    await ctx.switchboard.run_one(batch)
    delivery, = ctx.store.deliveries.list(trace_id=batch.id)
    assert delivery.node_id not in ctx.runtime.workers
    if task := ctx.runtime.lightweight.get(delivery.id):
        await task
    assert ctx.store.deliveries.require(delivery.id).status == "finished"
    assert delivery.node_id != director.id
    judge.assert_not_awaited()
    send, = ctx.store.sends.list(dlv_id=delivery.id)
    assert send.source_refs == [event.id]
    assert send.verdict.decision == ("block" if blocked else "allow")
    assert len(adapter_mock.sent) == (0 if blocked else 1)
    assert not ctx.stickers.auto_tasks


async def test_greeting_with_open_ask_or_action_uses_original_route(ctx, monkeypatch):
    monkeypatch.setattr(ctx.runtime, "deliver", AsyncMock())
    assert RoutingConfig().quick_ack_text == ctx.config.current.routing.quick_ack_text == ""
    await ctx.gate.ask("existing", ctx.nodes.director().id, AskOwnerArgs(question="怎么回复？",
        context={"who": "", "where": "", "quote": "", "guess": ""}, options=["谢谢", "稍后"], urgency="now"),
        notify=False)
    for text in ("谢谢", "发给老师"):
        batch, _ = await receive(ctx, text)
        await ctx.switchboard.run_one(batch)
        delivery, = ctx.store.deliveries.list(trace_id=batch.id)
        assert delivery.node_id == ctx.nodes.director().id
        assert not (delivery.facts or {}).get("lightweight_reply")


async def test_new_generation_releases_a_switchboard_waiting_on_old_judgment(ctx, monkeypatch):
    started = asyncio.Event()
    original = ctx.judge.judge_many

    async def judge(ids, inputs):
        if inputs["text"] == "帮我准备周四的会议通知。":
            started.set()
            await asyncio.Future()
        return await original(ids, inputs)

    monkeypatch.setattr(ctx.judge, "judge_many", judge)
    monkeypatch.setattr(ctx.runtime, "deliver", AsyncMock())
    old, first = await receive(ctx, "帮我准备周四的会议通知。")
    await ctx.switchboard.process(old)
    running = ctx.switchboard.tasks[old.place_key]
    await asyncio.wait_for(started.wait(), timeout=2)
    new, second = await receive(ctx, "改周五。")
    await asyncio.wait_for(asyncio.gather(running, return_exceptions=True), timeout=2)
    assert running.cancelled()
    await ctx.switchboard.run_one(new)
    delivery, = ctx.store.deliveries.list(trace_id=new.id)
    assert [event.id for event in delivery.events] == [first.id, second.id]
    assert not ctx.store.deliveries.list(trace_id=old.id)
