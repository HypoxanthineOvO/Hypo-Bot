import json
from types import SimpleNamespace
import httpx
import pytest
from hypo_agent.config.models import Question
from hypo_agent.judge.decisions import Decisions
from hypo_agent.schema import AgentError


def config():
    question = Question(text="这是什么事？", options=["chat", "task"])
    return SimpleNamespace(questions={"matter": question}, api_key_env="HYPO_TEST_DECISION_KEY",
        endpoint="https://decisions.invalid/v1/decisions", model="gpt-6-luna", timeout_s=.1)


def response(**changes):
    answer = {"type": "choice", "name": "matter", "choice": "task", "confidence": .92,
              "probabilities": [{"value": "chat", "probability": .04}, {"value": "task", "probability": .96}]}
    answer.update(changes)
    return {"model": "gpt-6-luna", "answers": [answer], "usage": {
        "input_tokens": 117, "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
        "output_tokens": 0, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 117}}


@pytest.mark.asyncio
async def test_request_and_success(monkeypatch):
    monkeypatch.setenv("HYPO_TEST_DECISION_KEY", "test-only-not-a-secret")
    def handle(request):
        data = json.loads(request.content)
        assert request.url.path == "/v1/decisions"
        assert data["questions"][0]["choices"][1]["value"] == "task"
        assert "_trace_id" not in data["input"]
        return httpx.Response(200, json=response(), headers={"x-request-id": "req_test_123"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        result = await Decisions(http).judge("matter", {"text": "帮我", "_trace_id": "bat_test"}, config())
    assert result.choice == "task" and result.confidence == .96 and result.latency_ms >= 0
    assert result.provider_confidence == .92
    assert result.input_tokens == 117 and result.cached_tokens == 0 and result.request_id == "req_test_123"


@pytest.mark.asyncio
async def test_request_without_usage_or_request_id(monkeypatch):
    monkeypatch.setenv("HYPO_TEST_DECISION_KEY", "test-only-not-a-secret")
    body = response()
    del body["usage"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body))) as http:
        result = await Decisions(http).judge("matter", {"text": "帮我"}, config())
    assert result.choice == "task"
    assert result.input_tokens is None and result.cached_tokens is None and result.request_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status,code,retryable", [(429, "rate_limited", True),
    (503, "unavailable", True), (401, "unauthorized", False), (400, "invalid_request", False)])
async def test_http_errors(monkeypatch, status, code, retryable):
    monkeypatch.setenv("HYPO_TEST_DECISION_KEY", "test-only-not-a-secret")
    transport = httpx.MockTransport(lambda request: httpx.Response(status, headers={"Retry-After": "2"}))
    async with httpx.AsyncClient(transport=transport) as http:
        with pytest.raises(AgentError) as error:
            await Decisions(http).judge("matter", {}, config())
    assert error.value.error.code == code and error.value.error.retryable == retryable
    assert error.value.error.retry_after_s == 2


@pytest.mark.asyncio
async def test_timeout(monkeypatch):
    monkeypatch.setenv("HYPO_TEST_DECISION_KEY", "test-only-not-a-secret")
    def handle(request):
        raise httpx.ReadTimeout("模拟超时", request=request)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        with pytest.raises(AgentError, match="超时"):
            await Decisions(http).judge("matter", {}, config())


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{}, response(choice="unknown"), response(confidence=2),
                                  response(confidence=True), {"answers": []}])
async def test_bad_format(monkeypatch, body):
    monkeypatch.setenv("HYPO_TEST_DECISION_KEY", "test-only-not-a-secret")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body))) as http:
        with pytest.raises(AgentError, match="格式不符"):
            await Decisions(http).judge("matter", {}, config())
