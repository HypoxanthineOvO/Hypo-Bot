from datetime import datetime, timedelta
from pathlib import Path

import yaml

import pytest

from hypo_agent.config.models import JudgesConfig
from hypo_agent.judge.inputs import (BatchJudgeContext, MessageContext, build_batch_questions,
                                     b2_question_ids, describe_xml_card, effective_b2)
from hypo_agent.judge.tests.probabilities import answer
from hypo_agent.switchboard.tests.helpers import accept, mock_effects, pump


def test_time_roles_and_batch_rules_are_independent():
    cfg = JudgesConfig.model_validate(yaml.safe_load(Path("config/judges.yaml").read_text()))
    cfg.include_message_times = cfg.include_speaker_identity = cfg.include_place_metadata = True
    times = [datetime.fromisoformat(x) for x in ("2026-11-18T07:01:00Z", "2026-11-18T07:02:30Z", "2026-11-19T08:00:00Z")]
    messages = (MessageContext("先约时间", "园丁", at=times[0]), MessageContext("五点行吗", sender_is_owner=True, at=times[1]))
    text = "先约时间\n五点行吗"
    ctx = BatchJudgeContext(text, messages, place_kind="group", last_message_at=times[1], evaluated_at=times[2])
    result = build_batch_questions(ctx, cfg).matter.inputs
    assert result["text"] == "11-18 周三 15:01 24h前 园丁：先约时间\n11-18 周三 15:02 24h前 本人：五点行吗"
    assert result["last_message_at"] == "2026-11-18T15:02:30+08:00"
    assert result["evaluated_at"] == "2026-11-19T16:00:00+08:00"
    assert result["owner_role_in_place"] == "未登记"
    assert result["group_size"] == result["group_members"] == "未知"
    assert describe_xml_card('<msg><appmsg><title>纸艺资料</title><url>http://localhost</url></appmsg></msg>') == "[链接卡片：纸艺资料]"
    assert b2_question_ids(True, True, False) == ("matter",)
    assert len(b2_question_ids(True, True, True)) == 4
    assert effective_b2("idea", {}, {}, True) == {"about_owner": 1, "needs_action": 1, "urgent": 0}
    assert effective_b2("task", {"about_owner": "否"}, {"urgent": .9}, False)["urgent"] == 0


@pytest.mark.asyncio
async def test_urgent_is_retained_in_journal_but_not_adopted(ctx, monkeypatch):
    import httpx
    import json

    mock_effects(ctx)
    cfg = ctx.config.current.judges
    cfg.implementation, cfg.model, cfg.api_key_env = "decisions", "mock", "TEST_V4_DECISIONS"
    cfg.endpoint, cfg.apply_question_rules = "https://decisions.invalid/v1/decisions", True
    monkeypatch.setenv(cfg.api_key_env, "test-only")

    def handle(request):
        payload = json.loads(request.content)
        selections = {"matter": "chat", "about_owner": "否", "needs_action": "否", "urgent": "是"}
        answers = [answer(q["name"], [c["value"] for c in q["choices"]], selections[q["name"]], .99)
                   for q in payload["questions"]]
        return httpx.Response(200, json={"model": "mock", "answers": answers})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        ctx.judge.decisions.http = http
        batch = await pump(ctx, await accept(ctx))
    assert batch.tags.matter.urgent == 0
    urgent, = [r for r in ctx.store.journal.list(trace_id=batch.id, module="B2") if r.detail.get("question_id") == "urgent"]
    assert urgent.outcome == "skipped" and urgent.summary == "和本人无关，未采用"
    assert urgent.detail["choice"] == "是"

def test_subsecond_future_messages_do_not_claim_to_be_recent(ctx):
    cfg = ctx.config.current.judges
    cfg.implementation = "gemini_decisions"
    cfg.include_message_times = True
    cfg.context_fields = ["history"]
    now = ctx.now()
    future = now + timedelta(milliseconds=500)
    msg = MessageContext("消息", at=future)
    batch = BatchJudgeContext(msg.text, (msg,), history=(msg,), last_message_at=future, evaluated_at=now)
    inputs = build_batch_questions(batch, cfg).matter.inputs
    for key in ("history", "text"):
        assert "消息" in inputs[key] and "刚刚" not in inputs[key] and "0s前" not in inputs[key]
