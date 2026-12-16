import pytest
from hypo_agent.fakes import FakeJudge
from hypo_agent.schema import AgentError


@pytest.mark.asyncio
async def test_fake_questions_are_independent():
    judge = FakeJudge("fixtures/judge.yaml")
    matter = await judge.judge("matter", {"text": "GPU 紧急进展"})
    urgent = await judge.judge("urgent", {"text": "GPU 紧急进展"})
    normal = await judge.judge("needs_action", {"text": "下午好"})
    assert matter.choice == "question" and urgent.choice == "是" and normal.choice == "否"
    judge.set_available(False)
    assert not judge.available
    with pytest.raises(AgentError):
        await judge.judge("matter", {})
    judge.set_available(True)
    assert (await judge.judge("matter", {})).choice == "chat"


@pytest.mark.asyncio
async def test_every_call_logs_success_or_failure(ctx):
    await ctx.judge.judge("matter", {"text": "GPU", "_trace_id": "bat_log",
                                      "_config_version": ctx.config.version})
    ctx.judge.set_available(False)
    with pytest.raises(AgentError):
        await ctx.judge.judge("matter", {"_trace_id": "bat_log"})
    rows = ctx.store.journal.list(trace_id="bat_log")
    assert [j.outcome for j in rows] == ["ok", "failed"]
    assert all(j.config_version == ctx.config.version for j in rows)
    assert not ctx.judge.available


@pytest.mark.asyncio
async def test_legacy_fixture_falls_back_by_question(tmp_path):
    fixture = tmp_path / "legacy.yaml"
    fixture.write_text("default: {choice: task, confidence: 0.95}\nrules: []\n")
    judge = FakeJudge(fixture)
    assert (await judge.judge("matter", {"text": "随便一件事"})).choice == "task"
    assert (await judge.judge("needs_action", {"text": "随便一件事"})).choice == "是"
    assert (await judge.judge("about_owner", {"text": "随便一件事"})).choice == "是"
    assert (await judge.judge("urgent", {})).choice == "否"
    assert (await judge.judge("gate_review", {})).choice == "含有"


@pytest.mark.asyncio
async def test_silent_probe_omits_only_failure_journal(ctx):
    inputs = {"text": "GPU", "_trace_id": "bat_probe", "_silent_failure": True}
    ctx.judge.set_available(False)
    with pytest.raises(AgentError):
        await ctx.judge.judge("matter", inputs)
    assert not ctx.judge.available and not ctx.store.journal.list(trace_id="bat_probe")
    ctx.judge.set_available(True)
    await ctx.judge.judge("matter", inputs)
    rows = ctx.store.journal.list(trace_id="bat_probe")
    assert ctx.judge.available and len(rows) == 1 and rows[0].outcome == "ok"
