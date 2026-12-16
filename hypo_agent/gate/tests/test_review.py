import pytest
from unittest.mock import AsyncMock
from hypo_agent.schema import *
from hypo_agent.config.models import Question
from hypo_agent.gate.tests.test_policy import make_send


@pytest.mark.asyncio
@pytest.mark.parametrize("label,confidence,choice,enabled,status", [
    ("schedule", .95, "不含", True, "sent"),
    ("schedule", .89, "不含", True, "waiting_ask"),
    ("schedule", .99, "含有", True, "waiting_ask"),
    ("schedule", .99, "不含", False, "waiting_ask"),
    ("unclassified", 1, "不含", True, "waiting_ask"),
    ("money", 1, "不含", True, "blocked")])
async def test_review_opt_in_and_non_overridable_classes(sent, make_send, label, confidence, choice, enabled, status):
    sent.config.current.gate.review_categories = [label] if enabled else []
    sent.config.current.judges.questions["gate_review"] = Question(
        text="是否包含这类信息", options=["含有", "不含"], threshold=.9)
    sent.judge.judge = AsyncMock(return_value=JudgeResult(choice=choice, confidence=confidence, model="fake"))
    result = await sent.gate.submit(make_send([label]))
    assert result.status == status
    if label in ("money", "unclassified") or not enabled:
        sent.judge.judge.assert_not_awaited()
    else:
        assert sent.judge.judge.call_args.args[0] == "gate_review"
        assert set(sent.judge.judge.call_args.args[1]) == {"info_class", "text"}


@pytest.mark.asyncio
async def test_review_cannot_downgrade_attachment(sent, make_send):
    sent.config.current.gate.review_categories = ["schedule"]
    sent.config.current.judges.questions["gate_review"] = Question(
        text="复查", options=["含有", "不含"], threshold=.9)
    sent.judge.judge = AsyncMock(return_value=JudgeResult(choice="不含", confidence=1, model="fake"))
    request = make_send()
    file = FileRef(id=new_id("fil"), path="test.txt", name="课表", mime="text/plain", size=1,
                   labels=[Label(info_class="schedule")], origin="test")
    sent.store.files.put(file)
    request.content.append(SendContent(type="file", file_id=file.id))
    assert (await sent.gate.submit(request)).status == "waiting_ask"
    sent.judge.judge.assert_not_awaited()


@pytest.mark.asyncio
async def test_review_unavailable_or_unconfigured_is_fail_closed(sent, make_send):
    sent.config.current.gate.review_categories = ["schedule"]
    sent.config.current.judges.questions.pop("gate_review", None)
    assert (await sent.gate.submit(make_send(["schedule"]))).status == "waiting_ask"
    sent.config.current.judges.questions["gate_review"] = Question(text="复查", options=["不含"], threshold=.9)
    sent.judge.judge = AsyncMock(side_effect=AgentError("unavailable", "暂不可用"))
    assert (await sent.gate.submit(make_send(["schedule"]))).status == "waiting_ask"


@pytest.mark.asyncio
@pytest.mark.parametrize("configured,expected", [(True, "课表与时间"), (False, "受限信息")])
async def test_gate_review_receives_display_name_instead_of_category_id(sent, make_send, configured, expected):
    sent.config.current.gate.review_categories = ["schedule"]
    sent.config.current.judges.questions["gate_review"] = Question(
        text="是否含<info_class>（<info_class_desc>）", options=["不含"], threshold=.9)
    if configured:
        sent.config.current.gate.info_class_names["schedule"] = expected
        sent.config.current.gate.info_class_descriptions["schedule"] = "具体的课程安排"
    else:
        sent.config.current.gate.info_class_names.pop("schedule", None)
    async def judge(question_id, inputs):
        assert question_id == "gate_review" and inputs["info_class"] == expected
        assert ("具体的课程安排" if configured else "受限信息") in inputs["info_class_desc"]
        return JudgeResult(choice="不含", confidence=1, model="fixture")
    sent.judge.judge = judge
    assert (await sent.gate.submit(make_send(["schedule"]))).status == "sent"
