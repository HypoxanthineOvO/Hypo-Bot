import pytest
from hypo_agent.schema import JudgeDetail, RouteDetail
from .helpers import accept, mock_effects, pump


@pytest.mark.asyncio
async def test_probabilities_are_data_and_summary_is_only_a_title(ctx):
    mock_effects(ctx)
    batch = await pump(ctx, await accept(ctx, place="unbound-group"))
    rows = ctx.store.journal.list(trace_id=batch.id)
    b2 = [j for j in rows if j.module == "B2"]
    assert len(b2) == 4
    assert {j.detail["question_id"] for j in b2} == {"matter", "about_owner", "needs_action", "urgent"}
    b3 = [j for j in rows if j.module == "B3"]
    assert len(b3) == 2 and {j.action for j in b3} == {"judge", "route"}
    for entry in rows:
        if entry.action == "judge":
            detail = JudgeDetail.model_validate(entry.detail)
            assert entry.confidence == detail.confidence
            assert "把握" not in entry.summary
        elif entry.module == "B3":
            assert RouteDetail.model_validate(entry.detail).target.name == "GPU 模拟器项目"
    assert batch.tags.matter.needs_action == .95 and batch.tags.owner_node[0].confidence == .9


@pytest.mark.asyncio
async def test_judge_task_confidence_is_preserved_in_detail(ctx):
    result = await ctx.judge.judge("matter", {"text": "帮我查件事", "_trace_id": "bat_percent"})
    entry = ctx.store.journal.list(trace_id="bat_percent")[0]
    assert entry.summary == "事项判断"
    assert result.confidence == entry.confidence == entry.detail["confidence"] == .97
