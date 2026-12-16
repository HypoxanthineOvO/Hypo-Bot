import asyncio
import json
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
import yaml

from hypo_agent.judge.decisions import build_request
from hypo_agent.judge.inputs import build_batch_questions
from hypo_agent.schema import (Guide, JudgeResult, JudgeScore, Place, PlaceProfile, PlaceTarget, RawEvent,
                               SendContent, SendRequest, Sender, new_id)
from hypo_agent.switchboard import routing
from hypo_agent.switchboard.state import initial_tags
from hypo_agent.switchboard.tagging import read_judge_context
from .helpers import mock_effects, pump


GROUP = "sim_qq:project-group"


@pytest.fixture
def chime_enabled(ctx):
    place = ctx.store.places.require(GROUP)
    place.speak_policy = "authorized"
    place.chime_in = True
    place.profile = PlaceProfile(purpose="讨论工程方案")
    ctx.store.places.put(place)
    cfg = ctx.config.current.judges
    cfg.apply_question_rules = True
    cfg.context_fields = []
    cfg.merge_owner_node = True


@pytest.fixture
def opted_in(ctx, monkeypatch, chime_enabled):
    mock_effects(ctx)
    ack = AsyncMock()
    monkeypatch.setattr(routing, "quick_ack", ack)
    return ack


async def receive(ctx, text="聊聊设计", *, key=GROUP, owner=False, mention=False, self_echo=False,
                  passive=False, attachment=None, lag_s=0):
    channel, room = key.split(":")
    ctx.clock_offset_s += 1
    raw = RawEvent(dedup_key=f"{channel}:{new_id('evt')}", occurred_at=ctx.now() - timedelta(seconds=lag_s),
        seen_from="owner" if channel == "sim_wechat_owner" else "assistant", from_self=self_echo,
        place=Place(id=room, title="测试群", kind="group"),
        sender=Sender(account="owner-qq" if owner else "junior-qq", display_name="群友"),
        content=[attachment or {"type": "text", "text": text}], mentions_assistant=mention, passive_system=passive)
    event, = await ctx.inbox.accept(channel, [raw])
    batch = ctx.store.batches.require(event.bat_id)
    if batch.status == "open":
        ctx.switchboard.close(batch, "window")
    return ctx.store.batches.require(batch.id), event


def plan(ctx, batch, event):
    batch.tags = initial_tags(ctx, event)
    config = ctx.config.current
    inputs = read_judge_context(ctx, batch, [event], config)
    return inputs, build_batch_questions(inputs, config.judges)


def judge_fixture(ctx, tmp_path, choice, confidence=0.7, *, keywords=("聊聊设计",)):
    fixture = tmp_path / "chime_in.yaml"
    key = "keywords" if keywords else "categories"
    rule = {"question": "chime_in", "choice": choice, "confidence": confidence, key: list(keywords) or ["chat"]}
    fixture.write_text(yaml.safe_dump({"rules": [rule]}), encoding="utf-8")
    ctx.config.current.judges.fixture = str(fixture)


async def test_owner_only_chime_in_keeps_the_matter_shortcut_and_reads_group_history(ctx, opted_in):
    await receive(ctx, "前一轮发言", self_echo=True)
    batch, event = await receive(ctx, owner=True)
    inputs, questions = plan(ctx, batch, event)
    assert inputs.chime_in_eligible and questions.only_matter
    assert questions.matter.ids == ("matter", "chime_in")
    assert questions.matter.inputs["group_purpose"] == "讨论工程方案"
    assert questions.matter.inputs["speaker"] == "本人"
    assert questions.matter.inputs["place"] == "群聊：测试群"
    assert questions.matter.inputs["mentions"] == ""
    assert "助手：前一轮发言" in questions.matter.inputs["history"]
    assert "聊聊设计" not in questions.matter.inputs["history"]
    definitions, wire = build_request(questions.matter.ids, questions.matter.inputs, ctx.config.current.judges)
    assert [question["name"] for question in definitions] == ["matter", "chime_in"]
    assert json.loads(json.loads(wire)["input"]) == questions.matter.inputs


@pytest.mark.parametrize("case", ["disabled", "unverified", "silent", "missing_place", "owner_view",
                                  "self_echo", "passive", "mention", "owner_mention", "missing_question"])
async def test_only_opted_in_authorized_unmentioned_assistant_view_is_eligible(ctx, opted_in, case):
    key = "sim_wechat_owner:project-group" if case == "owner_view" else GROUP
    card = ctx.store.places.require(GROUP)
    card.place_key = key
    if case == "disabled":
        card.chime_in = False
    if case in ("unverified", "silent"):
        card.speak_policy = case
    ctx.store.places.put(card)
    if case == "missing_question":
        ctx.config.current.judges.questions.pop("chime_in")
    batch, event = await receive(ctx, key=key, self_echo=case == "self_echo", passive=case == "passive",
                                 mention=case in ("mention", "owner_mention"), owner=case == "owner_mention")
    if case == "missing_place":
        batch.place_key = "sim_qq:unregistered-group"
    inputs, questions = plan(ctx, batch, event)
    assert not inputs.chime_in_eligible
    assert "chime_in" not in questions.matter.ids
    assert ("mention_intent" in questions.matter.ids) is (case == "mention")


async def test_image_only_batch_can_chime_in(ctx, opted_in, tmp_path):
    photo = ctx.store.path / "files" / "sim_qq" / "pet.png"
    photo.parent.mkdir(exist_ok=True)
    photo.write_bytes(b"image fixture")
    judge_fixture(ctx, tmp_path, "praise_or_vibe", keywords=())
    batch, event = await receive(ctx, attachment={"type": "image", "path": "sim_qq/pet.png"})
    inputs, questions = plan(ctx, batch, event)
    assert inputs.chime_in_eligible and "chime_in" in questions.matter.ids
    assert questions.matter.inputs["text"] == ""
    assert "图片" in questions.matter.inputs["attachments"]
    routed = await pump(ctx, batch)
    assert routed.tags.chime_in == "praise_or_vibe"
    delivery, = ctx.store.deliveries.list(trace_id=batch.id)
    assert delivery.events[0].content[0].file_id == event.content[0].file_id
    assert delivery.reply_place == GROUP
    opted_in.assert_not_awaited()


@pytest.mark.parametrize("choice,confidence,tag,reply", [
    ("help_or_fix", 0.7, "help_or_fix", True),
    ("tech_nudge", 0.95, "tech_nudge", True),
    ("praise_or_vibe", 0.9, "praise_or_vibe", True),
    ("stay_silent", 0.9, "stay_silent", False),
    ("stay_silent", 0.4, None, False),
])
async def test_threshold_and_reply_routing(ctx, opted_in, tmp_path, choice, confidence, tag, reply):
    judge_fixture(ctx, tmp_path, choice, confidence)
    batch, _ = await receive(ctx, owner=True)
    routed = await pump(ctx, batch)
    assert routed.tags.chime_in == tag
    results = ctx.store.journal.list(trace_id=batch.id, module="B2", action="judge")
    chime_in, = [entry for entry in results if entry.detail.get("question_id") == "chime_in"]
    assert chime_in.summary == "群聊主动插话判断"
    assert chime_in.detail["choice"] == choice
    deliveries = ctx.store.deliveries.list(trace_id=batch.id)
    if reply:
        assert routed.tags.route.reason == routing.GROUP_CHIME_IN
        delivery, = deliveries
        assert (delivery.node_id, delivery.expect, delivery.reply_place) == (
            "nd_00000000000000000000000002", "note", GROUP)
        assert delivery.tags.chime_in == tag
        ctx.runtime.deliver.assert_awaited_once()
    else:
        assert routed.tags.route.action == "record_only"
        assert not deliveries
    opted_in.assert_not_awaited()


async def test_legacy_fake_can_omit_chime_in(ctx, opted_in):
    judge_many = ctx.judge.judge_many

    async def old_fake(ids, inputs):
        assert "chime_in" in ids
        return await judge_many([question for question in ids if question != "chime_in"], inputs)

    ctx.judge.judge_many = old_fake
    batch, _ = await receive(ctx)
    routed = await pump(ctx, batch)
    assert routed.tags.chime_in is None and routed.tags.route.action == "record_only"


@pytest.mark.parametrize("owner", [False, True])
async def test_same_group_chimes_queue_behind_the_active_delivery(ctx, chime_enabled, tmp_path, monkeypatch, owner):
    judge_fixture(ctx, tmp_path, "help_or_fix")
    started, release = asyncio.Event(), asyncio.Event()
    submitted = []
    original_submit = ctx.runtime.backend.submit

    async def hold_first(ref, delivery):
        submitted.append(delivery)
        if len(submitted) == 1:
            started.set()
            await release.wait()
        await original_submit(ref, delivery)

    monkeypatch.setattr(ctx.runtime.backend, "submit", hold_first)
    batch, _ = await receive(ctx, "补充一下，聊聊设计", owner=owner)
    await pump(ctx, batch)
    first, = ctx.store.deliveries.list(trace_id=batch.id)
    worker = ctx.runtime.workers[first.node_id]
    queued = []
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        assert ctx.store.deliveries.require(first.id).status == "submitted"
        ctx.clock_offset_s += 5
        for text in ("补充一下，聊聊设计的边界", "补充一下，聊聊设计的例子"):
            batch, event = await receive(ctx, text, owner=owner)
            routed = await pump(ctx, batch)
            assert routed.status == "routed" and routed.tags.route.reason == routing.GROUP_CHIME_IN
            delivery, = ctx.store.deliveries.list(trace_id=batch.id)
            assert (delivery.status, delivery.reply_place, delivery.node_id) == ("queued", GROUP, first.node_id)
            assert [item.id for item in delivery.events] == [event.id]
            queued.append(delivery.id)
        assert [item.id for item in submitted] == [first.id]
    finally:
        release.set()
        await asyncio.wait_for(worker, timeout=3)
    assert [item.id for item in submitted] == [first.id, *queued]
    assert all(ctx.store.deliveries.require(item.id).status == "finished" for item in submitted)
    for item in submitted:
        hint = item.facts["behavior"]["chime_in"]
        assert "默认保持静默" in item.tags.route.reason
        assert hint.startswith("这轮主动插话默认保持静默。")
        assert "确有互动必要时，才在原群短回一两句" in hint
        assert "直接结束，不调用 outbox.send" in hint
        assert not ctx.store.sends.list(dlv_id=item.id)


async def test_late_group_message_routes_even_when_last_chime_has_no_newer_human_timestamp(ctx, opted_in, tmp_path):
    judge_fixture(ctx, tmp_path, "help_or_fix")
    first, _ = await receive(ctx)
    await pump(ctx, first)
    delivery, = ctx.store.deliveries.list(trace_id=first.id)
    delivery.status = "finished"
    ctx.store.deliveries.put(delivery)
    ctx.clock_offset_s += 6
    send = SendRequest(id=new_id("snd"), trace_id=first.id, dlv_id=delivery.id, from_node=delivery.node_id,
        kind="say", target=PlaceTarget(place=GROUP), content=[SendContent(type="text", text="可以先看边界")],
        content_hash="fixture", status="sent", channel_message_id="last-chime")
    ctx.store.sends.put(send, ctx.entry(first.id, "A4", "send", "已发送到群", refs={"snd_id": send.id}))

    batch, _ = await receive(ctx, "聊聊设计，我还有个关键说明", lag_s=3)
    assert (await pump(ctx, batch)).tags.route.reason == routing.GROUP_CHIME_IN
    followup, = ctx.store.deliveries.list(trace_id=batch.id)
    assert followup.status == "queued" and followup.reply_place == GROUP


async def test_judge_wire_uses_only_eligible_prior_group_and_tag_decision_rules(ctx, opted_in):
    place = ctx.store.places.require(GROUP)
    place.tags = ["讨论"]
    place.profile.tone = "一般措辞风格"
    ctx.store.places.put(place)
    batch, event = await receive(ctx)
    before = event.occurred_at - timedelta(seconds=1)
    scoped = ctx.store.guides.put(Guide(id="group-policy", scopes=[f"place:{GROUP}", "tag:讨论"],
        body="称呼用甲同学", confirmed_at=before, version=1,
        parameters={"chime_in": {"silence": "仅在明确求助时接话"}}))
    ctx.store.guides.put(Guide(id="tag-policy", scopes=["tag:讨论"], body="标签详细例子", confirmed_at=before,
        version=1, parameters={"chime_in": {"participation": "欢迎简短核对事实", "tone": "不打断成员讨论"}}))
    for id, scope, at in [("future", f"place:{GROUP}", event.occurred_at), ("other", "place:sim_qq:other", before)]:
        ctx.store.guides.put(Guide(id=id, scopes=[scope], body="", confirmed_at=at, version=1,
            parameters={"chime_in": {"silence": "不应发给判断器"}}))

    def wire():
        _, questions = plan(ctx, batch, event)
        _, raw = build_request(questions.matter.ids, questions.matter.inputs, ctx.config.current.judges)
        return json.loads(json.loads(raw)["input"])

    first = wire()
    assert first["chime_in_rules"].splitlines() == ["本群・静默：仅在明确求助时接话",
        "标签・参与：欢迎简短核对事实", "标签・参与语气：不打断成员讨论"]
    ctx.store.guides.put(scoped.model_copy(update={"body": "称呼用乙同学", "version": 2}))
    assert wire() == first
    scoped.parameters.chime_in.silence = "已有群友解答时保持静默"
    ctx.store.guides.put(scoped.model_copy(update={"version": 3}))
    changed = wire()
    assert changed.pop("chime_in_rules").startswith("本群・静默：已有群友解答时保持静默")
    assert changed == {key: value for key, value in first.items() if key != "chime_in_rules"}
    event.mentions_assistant = True
    assert "chime_in_rules" not in wire()


async def test_routing_retry_reuses_persisted_chime_in_delivery(ctx, opted_in):
    batch, event = await receive(ctx)
    batch.tags = initial_tags(ctx, event)
    batch.tags.chime_in = "help_or_fix"
    cfg = ctx.config.at(batch.config_version)
    ctx.runtime.deliver.side_effect = [ConnectionError, None]
    with pytest.raises(ConnectionError):
        await routing.route(ctx, batch, [event], cfg)
    delivery, = ctx.store.deliveries.list(trace_id=batch.id)
    assert delivery.status == "queued"
    await routing.route(ctx, batch, [event], cfg)
    assert ctx.store.deliveries.list(trace_id=batch.id) == [delivery]
    assert ctx.store.batches.require(batch.id).tags.route.reason == routing.GROUP_CHIME_IN
    opted_in.assert_not_awaited()


async def test_fresh_human_messages_allow_chime_in_without_a_streak_or_daily_cap(ctx, opted_in, tmp_path):
    fixture = tmp_path / "chime_in.yaml"
    fixture.write_text(yaml.safe_dump({"rules": [
        {"question": "chime_in", "choice": "tech_nudge", "confidence": 0.9, "keywords": ["聊聊设计"]},
        {"question": "chime_in", "choice": "stay_silent", "confidence": 0.9, "keywords": ["收到"]},
    ]}), encoding="utf-8")
    ctx.config.current.judges.fixture = str(fixture)

    async def process(text):
        batch, _ = await receive(ctx, text)
        result = await pump(ctx, batch)
        for delivery in ctx.store.deliveries.list(trace_id=batch.id):
            delivery.status = "finished"
            ctx.store.deliveries.put(delivery)
        return result

    for _ in range(4):
        assert (await process("聊聊设计")).tags.route.reason == routing.GROUP_CHIME_IN
    for _ in range(6):
        assert (await process("收到")).tags.route.action == "record_only"
        assert (await process("聊聊设计")).tags.route.reason == routing.GROUP_CHIME_IN
    assert ctx.runtime.deliver.await_count == 10
    opted_in.assert_not_awaited()


async def test_regular_needs_action_takes_priority_over_chime_in(ctx, opted_in, tmp_path):
    judge_fixture(ctx, tmp_path, "tech_nudge", keywords=("GPU",))
    batch, _ = await receive(ctx, "GPU 进展")
    routed = await pump(ctx, batch)
    assert routed.tags.chime_in == "tech_nudge"
    assert routed.tags.route.reason == "归属明确且需要处理"
    opted_in.assert_awaited_once()


@pytest.mark.parametrize("threshold,scores,expected_tag,expected_reason", [
    (0.70, {"help_or_fix": 0.50, "tech_nudge": 0.38, "praise_or_vibe": 0.02, "stay_silent": 0.10},
     "help_or_fix", routing.GROUP_CHIME_IN),
    (0.50, {"help_or_fix": 0.015, "tech_nudge": 0.143, "praise_or_vibe": 0.455, "stay_silent": 0.387},
     "praise_or_vibe", routing.GROUP_CHIME_IN),
    (0.40, {"help_or_fix": 0.01, "tech_nudge": 0.12, "praise_or_vibe": 0.32, "stay_silent": 0.55},
     "praise_or_vibe", routing.GROUP_CHIME_IN),
    (0.40, {"help_or_fix": 0.01, "tech_nudge": 0.09, "praise_or_vibe": 0.25, "stay_silent": 0.65},
     "stay_silent", "无需动作，只记流水账"),
    (0.70, {"help_or_fix": 0.10, "tech_nudge": 0.15, "praise_or_vibe": 0.20, "stay_silent": 0.55},
     None, "无需动作，只记流水账"),
])
async def test_split_positive_chime_in_scores(ctx, opted_in, threshold, scores, expected_tag, expected_reason):
    ctx.config.current.judges.questions["chime_in"].threshold = threshold
    original = ctx.judge.judge_many
    top_choice, top_conf = max(scores.items(), key=lambda pair: pair[1])

    async def split_judge(ids, inputs):
        res = await original(ids, inputs)
        if "chime_in" in res:
            res["chime_in"] = JudgeResult(
                choice=top_choice, confidence=top_conf, model="fake-test",
                scores=[JudgeScore(option=k, p=v) for k, v in scores.items()],
            )
        return res

    ctx.judge.judge_many = split_judge
    batch, _ = await receive(ctx, "聊聊这个设计方案", owner=True)
    routed = await pump(ctx, batch)
    assert routed.tags.chime_in == expected_tag
    assert routed.tags.route.reason == expected_reason
