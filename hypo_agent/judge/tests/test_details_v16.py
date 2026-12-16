import pytest
from hypo_agent.schema import AgentError, JudgeDetail
from hypo_agent.switchboard.tests.helpers import accept, mock_effects, pump


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [True, False])
async def test_bulky_inputs_are_written_once_per_request(ctx, available):
    ids = ["matter", "about_owner", "needs_action", "urgent"]
    inputs = {"text": "GPU 进展", "history": "先前的对话" * 100, "place_context": "场所背景" * 100}
    ctx.judge.set_available(available)
    request = ctx.judge.judge_many(ids, {**inputs, "_trace_id": "dedup_inputs"})
    if available:
        await request
    else:
        with pytest.raises(AgentError):
            await request
    details = [JudgeDetail.model_validate(row.detail) for row in ctx.store.journal.list(trace_id="dedup_inputs")]
    assert len(details) == 4
    assert {detail.question_id: detail.inputs for detail in details} == {
        id: inputs if id == "matter" else {"text": inputs["text"]} for id in ids
    }


@pytest.mark.asyncio
async def test_fake_distributions_and_b2_details_are_complete_and_deterministic(ctx):
    ids = ["matter", "about_owner", "needs_action", "urgent"]
    first = await ctx.judge.judge_many(ids, {"text": "GPU 进展", "_trace_id": "bat_scores"})
    again = await ctx.judge.judge_many(ids, {"text": "GPU 进展", "_trace_id": "bat_scores_again"})
    for id in ids:
        result = first[id]
        options = ctx.config.current.judges.questions[id].options
        assert [s.option for s in result.scores] == options
        assert sum(s.p for s in result.scores) == pytest.approx(1)
        assert max(s.p for s in result.scores) == result.confidence
        assert next(s.p for s in result.scores if s.option == result.choice) == result.confidence
        assert result.scores == again[id].scores
    rows = ctx.store.journal.list(trace_id="bat_scores")
    assert len(rows) == 4 and len({r.at for r in rows}) == 1
    assert len({r.duration_ms for r in rows}) == 1
    assert len({r.detail["latency_ms"] for r in rows}) == 1
    for row in rows:
        detail = JudgeDetail.model_validate(row.detail)
        assert detail.options == ctx.config.current.judges.questions[detail.question_id].options
        assert detail.scores == first[detail.question_id].scores
        assert detail.provider_confidence is first[detail.question_id].provider_confidence is None
        assert detail.inputs == {"text": "GPU 进展"}
        assert detail.impl == "fake" and detail.threshold == ctx.config.current.judges.questions[detail.question_id].threshold
        assert detail.question and detail.model and detail.latency_ms >= 0
    mock_effects(ctx)
    batch = await pump(ctx, await accept(ctx))
    assert len(ctx.store.journal.list(trace_id=batch.id, module="B2")) == 4
    for row in ctx.store.journal.list(trace_id=batch.id, module="B2"):
        JudgeDetail.model_validate(row.detail)


@pytest.mark.asyncio
async def test_failed_requests_have_null_results_and_one_group_per_retry(ctx):
    from collections import defaultdict
    mock_effects(ctx)
    ctx.config.current.runtime.retry_interval_s = 0
    ctx.judge.set_available(False)
    batch = await pump(ctx, await accept(ctx))
    rows = [row for row in ctx.store.journal.list(trace_id=batch.id, module="B2")
            if row.detail.get("kind") == "judge"]
    groups = defaultdict(list)
    for row in rows:
        detail = JudgeDetail.model_validate(row.detail)
        assert detail.choice is None and detail.confidence is None and detail.model is None
        assert detail.provider_confidence is None
        assert detail.scores == [] and detail.error.code == "unavailable"
        assert detail.inputs == {"text": "GPU 进展"} and detail.options
        groups[row.at].append(row)
    assert len(groups) == ctx.config.current.runtime.retries + 1
    assert all(len(group) == 4 for group in groups.values())
    assert all(len({row.duration_ms for row in group}) == 1 for group in groups.values())
    assert all(len({row.detail["latency_ms"] for row in group}) == 1 for group in groups.values())
