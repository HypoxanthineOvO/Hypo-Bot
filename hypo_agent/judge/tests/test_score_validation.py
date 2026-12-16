import httpx
import pytest
from hypo_agent.schema import AgentError
from hypo_agent.judge.decisions import Decisions
from .test_decisions import config, response


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["absent", "missing", "duplicate", "sum", "not_max", "near_max", "bool"])
async def test_real_distribution_is_complete_consistent_and_never_invented(monkeypatch, fault):
    monkeypatch.setenv("HYPO_TEST_DECISION_KEY", "test-only-not-a-secret")
    data = response()
    item = data["answers"][0]
    if fault == "absent":
        item.pop("probabilities")
    elif fault == "missing":
        item["probabilities"].pop()
    elif fault == "duplicate":
        item["probabilities"].append(dict(item["probabilities"][0]))
    elif fault == "sum":
        item["probabilities"][0]["probability"] = .040002
    elif fault == "not_max":
        item["probabilities"] = [{"value": "chat", "probability": .9}, {"value": "task", "probability": .1}]
    elif fault == "near_max":
        item["probabilities"] = [{"value": "chat", "probability": .5000002}, {"value": "task", "probability": .4999998}]
    else:
        item["probabilities"][0]["probability"] = True
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=data))) as http:
        with pytest.raises(AgentError):
            await Decisions(http).judge("matter", {}, config())


@pytest.mark.asyncio
async def test_real_distribution_is_taken_from_service_without_redistribution(monkeypatch):
    monkeypatch.setenv("HYPO_TEST_DECISION_KEY", "test-only-not-a-secret")
    data = response(confidence=.6, probabilities=[
        {"value": "chat", "probability": .1999995}, {"value": "task", "probability": .8}])
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=data))) as http:
        result = await Decisions(http).judge("matter", {}, config())
    assert {s.option: s.p for s in result.scores} == {"chat": .1999995, "task": .8}
    assert result.confidence == .8 and result.provider_confidence == .6


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["chat", "task"])
async def test_any_tied_maximum_is_accepted(monkeypatch, choice):
    monkeypatch.setenv("HYPO_TEST_DECISION_KEY", "test-only-not-a-secret")
    data = response(choice=choice, confidence=0, probabilities=[
        {"value": "chat", "probability": .5}, {"value": "task", "probability": .5}])
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=data))) as http:
        result = await Decisions(http).judge("matter", {}, config())
    assert result.choice == choice and result.confidence == .5 and result.provider_confidence == 0
