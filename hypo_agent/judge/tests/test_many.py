from unittest.mock import AsyncMock
import pytest
from hypo_agent.fakes import FakeJudge
from hypo_agent.schema import AgentError
from hypo_agent.switchboard.tests.helpers import accept, mock_effects, pump


@pytest.mark.asyncio
async def test_fake_many_deduplicates_and_empty_does_not_read_fixture():
    fake = FakeJudge("fixtures/judge.yaml")
    results = await fake.judge_many(["matter", "needs_action", "matter"], {"text": "GPU 进展"})
    assert list(results) == ["matter", "needs_action"]
    assert results["matter"].choice == "question" and results["needs_action"].choice == "是"
    offline = FakeJudge("does-not-exist.yaml")
    offline.set_available(False)
    assert await offline.judge_many([], {}) == {}


@pytest.mark.asyncio
async def test_fake_many_rejects_partial_failure(tmp_path):
    fixture = tmp_path / "bad-many.yaml"
    fixture.write_text("defaults:\n  matter: {choice: task, confidence: 0.9}\n  needs_action: {choice: 是, confidence: 2}\n")
    with pytest.raises(AgentError):
        await FakeJudge(fixture).judge_many(["matter", "needs_action"], {})


@pytest.mark.asyncio
async def test_many_wrapper_logs_each_success_and_one_failed_request(ctx):
    results = await ctx.judge.judge_many(["matter", "needs_action", "matter"],
        {"text": "GPU", "_trace_id": "bat_many"})
    assert len(results) == 2
    rows = ctx.store.journal.list(trace_id="bat_many")
    assert [r.detail["question_id"] for r in rows] == ["matter", "needs_action"]
    ctx.judge.set_available(False)
    with pytest.raises(AgentError):
        await ctx.judge.judge_many(["matter", "needs_action"], {"_trace_id": "bat_many_failed"})
    failures = ctx.store.journal.list(trace_id="bat_many_failed")
    assert len(failures) == 2 and all(row.outcome == "failed" for row in failures)
    assert [row.detail["question_id"] for row in failures] == ["matter", "needs_action"]
    assert failures[0].at == failures[1].at and failures[0].duration_ms == failures[1].duration_ms
    assert await ctx.judge.judge_many([], {"_trace_id": "bat_many_empty"}) == {}
    assert not ctx.store.journal.list(trace_id="bat_many_empty")


@pytest.mark.asyncio
async def test_b2_uses_one_many_call_per_batch(ctx):
    mock_effects(ctx)
    original = ctx.judge.judge_many
    ctx.judge.judge_many = AsyncMock(side_effect=original)
    ctx.judge.judge = AsyncMock(side_effect=AssertionError("B2 不应逐问请求"))
    batch = await pump(ctx, await accept(ctx))
    assert batch.status == "routed"
    assert ctx.judge.judge_many.await_count == 1
    assert ctx.judge.judge_many.call_args.args[0] == ["matter", "about_owner", "needs_action", "urgent"]
    assert not ctx.judge.judge.called
    assert len(ctx.store.journal.list(trace_id=batch.id, module="B2")) == 4


@pytest.mark.asyncio
async def test_partial_result_never_writes_partial_success_journal(ctx):
    from hypo_agent.schema import JudgeResult
    fixture = ctx.config.current.judges.fixture
    await ctx.judge.judge_many(["matter"], {"text": "GPU"})
    ctx.judge.fakes[fixture].judge_many = AsyncMock(return_value={
        "matter": JudgeResult(choice="question", confidence=.95, model="mock")})
    with pytest.raises(AgentError):
        await ctx.judge.judge_many(["matter", "needs_action"], {"_trace_id": "bat_partial"})
    rows = ctx.store.journal.list(trace_id="bat_partial")
    assert len(rows) == 2 and all(row.outcome == "failed" for row in rows)
    assert len({row.at for row in rows}) == 1
