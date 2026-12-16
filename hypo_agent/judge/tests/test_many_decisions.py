import json
from types import SimpleNamespace
import httpx
import pytest
from hypo_agent.config.models import Question
from hypo_agent.judge.decisions import Decisions
from hypo_agent.schema import AgentError
from .probabilities import answer


def config():
    return SimpleNamespace(questions={
        "matter": Question(text="这是什么事？", options=["chat", "task"]),
        "needs_action": Question(text="要处理吗？", options=["是", "否"])},
        api_key_env="HYPO_TEST_DECISION_KEY", endpoint="https://decisions.invalid/v1/decisions",
        model="gpt-6-luna", timeout_s=.1)


def answers():
    return [answer("matter", ["chat", "task"], "task", .96),
            answer("needs_action", ["是", "否"], "是", .95)]


@pytest.mark.asyncio
async def test_decisions_many_is_one_http_request_with_unique_questions(monkeypatch):
    monkeypatch.setenv("HYPO_TEST_DECISION_KEY", "test-only-not-a-secret")
    requests = []
    def handle(request):
        body = json.loads(request.content)
        requests.append(body)
        assert [q["name"] for q in body["questions"]] == ["matter", "needs_action"]
        assert "_trace_id" not in body["input"]
        return httpx.Response(200, json={"model": "mock", "answers": answers()})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = Decisions(http)
        result = await client.judge_many(["matter", "needs_action", "matter"],
            {"text": "帮我", "_trace_id": "bat_many"}, config())
        assert list(result) == ["matter", "needs_action"] and len(requests) == 1
        assert await client.judge_many([], {}, config()) == {} and len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing", "duplicate", "bad_choice", "bad_confidence"])
async def test_decisions_many_is_all_or_nothing(monkeypatch, fault):
    monkeypatch.setenv("HYPO_TEST_DECISION_KEY", "test-only-not-a-secret")
    items = answers()
    if fault == "missing":
        items.pop()
    elif fault == "duplicate":
        items.append(dict(items[-1]))
    elif fault == "bad_choice":
        items[-1]["choice"] = "other"
    else:
        items[-1]["confidence"] = 2
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"model": "mock", "answers": items}))
    async with httpx.AsyncClient(transport=transport) as http:
        with pytest.raises(AgentError):
            await Decisions(http).judge_many(["matter", "needs_action"], {}, config())


@pytest.mark.asyncio
async def test_b2_sends_one_actual_mock_http_request(ctx, monkeypatch):
    from hypo_agent.switchboard.tests.helpers import accept, mock_effects, pump
    mock_effects(ctx)
    monkeypatch.setenv("HYPO_TEST_DECISION_KEY", "test-only-not-a-secret")
    cfg = ctx.config.current.judges
    cfg.implementation, cfg.model = "decisions", "mock"
    cfg.api_key_env, cfg.endpoint = "HYPO_TEST_DECISION_KEY", "https://decisions.invalid/v1/decisions"
    requests = []
    def handle(request):
        body = json.loads(request.content)
        requests.append(body)
        assert [q["name"] for q in body["questions"]] == ["matter", "about_owner", "needs_action", "urgent"]
        items = [answer(q["name"], [c["value"] for c in q["choices"]],
                  "question" if q["name"] == "matter" else "否" if q["name"] == "urgent" else "是", .95)
                 for q in body["questions"]]
        for item in items:
            item["confidence"] = .94 if item["name"] == "matter" else .9
        return httpx.Response(200, json={"model": "mock", "answers": items})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        ctx.judge.decisions.http = http
        batch = await pump(ctx, await accept(ctx))
    assert batch.status == "routed" and len(requests) == 1
    assert batch.tags.matter.about_owner == .95 and batch.tags.matter.needs_action == .95
    assert batch.tags.matter.urgent == pytest.approx(.05)
    entries = ctx.store.journal.list(trace_id=batch.id, module="B2")
    assert len(entries) == 4
    for entry in entries:
        assert entry.confidence == entry.detail["confidence"] == .95
        assert entry.detail["provider_confidence"] == (.94 if entry.detail["question_id"] == "matter" else .9)


async def test_group_mention_decisions_query_contains_history(ctx, monkeypatch):
    from hypo_agent.switchboard.tests.helpers import accept, mock_effects, pump

    mock_effects(ctx)
    monkeypatch.setenv("HYPO_TEST_DECISION_KEY", "fixture-only")
    cfg = ctx.config.current.judges
    cfg.implementation, cfg.model = "decisions", "mock"
    cfg.api_key_env, cfg.endpoint = "HYPO_TEST_DECISION_KEY", "https://decisions.invalid/v1/decisions"
    cfg.context_fields = []
    prior = await accept(ctx, text="前一条是玩笑")
    ctx.clock_offset_s += 1
    batch = await accept(ctx, text="我刚刚开玩笑，现在认真请教", mention=True)
    place = ctx.store.places.require(batch.place_key)
    place.speak_policy = "authorized"
    ctx.store.places.put(place)
    requests = []

    def handle(request):
        body = json.loads(request.content)
        requests.append(body)
        choices = {"matter": "chat", "about_owner": "否", "needs_action": "否", "urgent": "否",
                   "mention_intent": "serious"}
        items = [answer(q["name"], [c["value"] for c in q["choices"]], choices[q["name"]], .95)
                 for q in body["questions"]]
        return httpx.Response(200, json={"model": "mock", "answers": items})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        ctx.judge.decisions.http = http
        judged = await pump(ctx, batch)
    assert ctx.store.batches.require(prior.id).tags.mention_intent is None
    assert judged.tags.mention_intent == "serious" and judged.tags.route.action == "direct"
    ordinary, addressed = requests
    assert "history" not in json.loads(ordinary["input"])
    question = next(q for q in addressed["questions"] if q["name"] == "mention_intent")
    assert "history" in question["instructions"]
    assert [c["value"] for c in question["choices"]] == ["serious", "playful", "troll_or_inject", "filler"]
    inputs = json.loads(addressed["input"])
    assert "前一条是玩笑" in inputs["history"]
    assert inputs["mentions"] == "提到助手" and "学弟小王" in inputs["speaker"]
