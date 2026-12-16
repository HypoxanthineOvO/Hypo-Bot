import json
import httpx
import pytest
from hypo_agent.judge.display import gate_review_inputs
from hypo_agent.schema import AgentError
from .probabilities import answer


@pytest.mark.asyncio
async def test_gate_review_uses_display_name_in_question_and_log(ctx, monkeypatch):
    monkeypatch.setenv("HYPO_TEST_DISPLAY_KEY", "test-only-not-a-secret")
    cfg = ctx.config.current.judges
    cfg.implementation, cfg.model = "decisions", "mock"
    cfg.api_key_env, cfg.endpoint = "HYPO_TEST_DISPLAY_KEY", "https://decisions.invalid/v1/decisions"
    name = ctx.config.current.gate.info_class_names["money"]
    def handle(request):
        body = json.loads(request.content)
        question = body["questions"][0]
        assert name in question["instructions"] and "<info_class>" not in question["instructions"]
        assert "money" not in question["instructions"]
        assert json.loads(body["input"])["info_class"] == name
        return httpx.Response(200, json={"model": "mock", "answers": [
            answer("gate_review", ["含有", "不含"], "不含", .99)]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        ctx.judge.decisions.http = http
        result = await ctx.judge.judge("gate_review", {"text": "你好", "info_class": name, "_trace_id": "bat_display"})
    assert result.choice == "不含"
    entry = ctx.store.journal.list(trace_id="bat_display")[0]
    assert entry.summary == "发出前复查"
    assert name in entry.detail["question"] and "<info_class>" not in entry.detail["question"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["money", "project_progress", "not_a_display_id", "", None])
async def test_review_rejects_raw_ids_missing_or_unknown_names(ctx, name):
    with pytest.raises(AgentError, match="显示名"):
        await ctx.judge.judge("gate_review", {"text": "你好", "info_class": name})


@pytest.mark.asyncio
async def test_review_accepts_safe_unknown_class_display_name(ctx):
    result = await ctx.judge.judge("gate_review", {"text": "你好", "info_class": "受限信息"})
    assert result.choice == "含有"


def test_gate_review_description_by_display_name_and_generic_fallback(ctx):
    gate = ctx.config.current.gate
    gate.info_class_descriptions = {"money": "付款金额和账单"}
    name = gate.info_class_names["money"]
    text = "待发文字"
    template = "是否含<info_class>（<info_class_desc>）？"
    explicit = gate_review_inputs(gate, template, text, info_class_id="money")
    assert gate_review_inputs(gate, template, text, display_name=name) == explicit
    assert explicit == {"text": text, "info_class": name, "info_class_desc": "付款金额和账单"}
    fallback = gate_review_inputs(gate, template, text, info_class_id="unknown")
    assert fallback["info_class"] == "受限信息" and "规章" in fallback["info_class_desc"]
    assert gate_review_inputs(gate, "是否含<info_class>？", text, display_name=name) == {"text": text, "info_class": name}
