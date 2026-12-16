import json
from types import SimpleNamespace

import httpx
import pytest

from hypo_agent.judge.decisions import Decisions
from hypo_agent.judge.inputs import MessageContext, b2_inputs, build_batch_questions, owner_node_inputs
from hypo_agent.schema import Content, Event, Place, Sender
from hypo_agent.switchboard.state import initial_tags, text_of
from hypo_agent.switchboard.tagging import read_judge_context
from .test_decisions import config, response


@pytest.mark.asyncio
async def test_choice_descriptions_use_local_override_config_and_value_in_order(monkeypatch):
    monkeypatch.setenv("HYPO_TEST_DECISION_KEY", "test-only-not-a-secret")
    cfg = config()
    cfg.questions["matter"].option_descriptions = {"chat": "聊天", "task": "任务"}
    payloads = []

    def handle(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(200, json=response())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = Decisions(http)
        await client.judge("matter", {"text": "日程", "_option_descriptions": {"chat": "闲聊说明"}}, cfg)
        cfg.questions["matter"].option_descriptions.clear()
        await client.judge("matter", {"text": "日程"}, cfg)
    assert all(json.loads(p["input"]) == {"text": "日程"} for p in payloads)
    assert [[c["description"] for c in p["questions"][0]["choices"]] for p in payloads] == [
        ["闲聊说明", "任务"], ["chat", "task"]]


def test_owner_choices_preserve_ids_and_public_candidates():
    n = SimpleNamespace(id="nd_facts_moss", name="园艺", scope="温室修缮")
    assert owner_node_inputs([n]) == {"candidates":[{"id":"nd_facts_moss", "name":"园艺", "scope":"温室修缮"}],
        "_options":["nd_facts_moss", "none"], "_option_descriptions": {
            "nd_facts_moss": "园艺：温室修缮", "none": "不属于以上任何部门，或看不出归属"}}


def test_batch_context_uses_last_speaker_and_batch_mentions(ctx):
    place = Place(id="garden", kind="group", title="园艺讨论")
    common = dict(kind="message", bat_id="bat_fixture", place=place, occurred_at=ctx.now(), received_at=ctx.now())
    events = [Event(id="evt_1", dedup_key="fixture/1", channel_id="console", mentions_owner=True,
                    content=[Content(type="text", text="周五安排\n还没定")], **common),
              Event(id="evt_2", dedup_key="fixture/2", channel_id="sim_qq", mentions_assistant=True,
                    sender=Sender(account="raw_someone", display_name="阿林"),
                    content=[Content(type="text", text="可以再议")], **common)]
    batch = SimpleNamespace(place_key="sim_qq:garden", tags=initial_tags(ctx, events[-1]))
    text = text_of(events)
    cfg = ctx.config.current
    cfg.judges.questions.pop("mention_intent")
    def inputs(fields):
        cfg.judges.context_fields = fields
        return build_batch_questions(read_judge_context(ctx, batch, events, cfg), cfg.judges).matter.inputs

    assert inputs([]) == {"text": text}
    assert inputs(["place"]) == {"text": text, "place": "群聊：园艺讨论"}
    assert inputs(["place", "speaker", "mentions"]) == {
        "text": "本人：周五安排\n本人：还没定\n阿林：可以再议", "place": "群聊：园艺讨论",
        "speaker": "他人：阿林", "mentions": "提到本人、提到助手"}


def test_context_keeps_canonical_text_if_message_content_differs():
    messages = [MessageContext("别的内容", sender_is_owner=True), MessageContext("待查", sender_name="阿林")]
    assert b2_inputs("脱敏文本", ["speaker", "mentions"], messages=messages) == {
        "text": "脱敏文本", "speaker": "他人：阿林", "mentions": ""}
