import pytest
from unittest.mock import AsyncMock
from hypo_agent.schema import *
from hypo_agent.schema.journal_details import GateDetail
from hypo_agent.gate.tests.test_recipient_v15 import group_context, delivery, request


def gate_entry(ctx, snd_id, module="E1"):
    return next(entry for entry in reversed(ctx.store.journal.list(limit=None))
                if entry.module == module and entry.refs.snd_id == snd_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("case,decision,result,level", [("allow", "allow", "pass", 2),
    ("low", "ask_owner", "insufficient", 0), ("never", "block", "never", 1),
    ("unbound", "ask_owner", "insufficient", 0), ("owner", "allow", None, None)])
async def test_gate_detail_matches_actual_sources_levels_and_verdict(group_context, case, decision, result, level):
    ctx, node = group_context
    junior = next(person for person in ctx.store.persons.list() if person.name == "学弟小王")
    origin = delivery(ctx, node, person=junior if case != "low" else None)
    category = "money" if case == "never" else "project_file"
    outgoing = request(node, origin, info_class=category)
    if case == "owner":
        outgoing.target = OwnerTarget(owner_tier="info")
    if case == "unbound":
        node.places = []
        ctx.store.nodes.put(node)
    await ctx.gate.submit(outgoing)
    detail = GateDetail.model_validate(gate_entry(ctx, outgoing.id).detail)
    assert detail.decision == decision
    assert detail.labels[0].label.info_class == category
    assert detail.labels[0].label.name and detail.labels[0].label.node_name == node.name
    assert detail.labels[0].sources == ["session_extra"]
    if case == "owner":
        assert detail.recipient.kind == "owner" and detail.recipient.person.name == ctx.owner().name
        assert detail.checks == []
    else:
        assert detail.recipient.kind == "group" and detail.recipient.place.name
        assert bool(detail.recipient.speaker) == (case != "low")
        check = detail.checks[0]
        assert check.result == result and check.recipient_level == check.calculation.result == level
        assert check.required_level == ctx.store.rules.require(category).min_level
        assert check.calculation.place_level == 2
        assert check.calculation.fixed_to_node == (None if case == "never" else case != "unbound")
        assert check.calculation.speaker_level == (0 if case == "low" else 1 if case == "never" else 2)
        assert check.calculation.person_level is None and check.calculation.explanation


@pytest.mark.asyncio
async def test_gate_detail_keeps_multiple_real_label_sources_and_seen_only_label(group_context):
    ctx, node = group_context
    junior = next(person for person in ctx.store.persons.list() if person.name == "学弟小王")
    origin = delivery(ctx, node, person=junior)
    label = Label(info_class="project_file", node_id=node.id)
    node.base_labels, node.seen_labels = [label], [Label(info_class="schedule")]
    ctx.store.nodes.put(node)
    ctx.store.append_delivery_labels(origin.id, [label])
    outgoing = request(node, origin)
    file = FileRef(id=new_id("fil"), path="x.txt", name="项目文件", mime="text/plain", size=1, labels=[label], origin="test")
    ctx.store.files.put(file)
    outgoing.content.append(SendContent(type="file", file_id=file.id))
    original = outgoing.model_copy(update={"id": new_id("snd"), "labels": [label], "content_hash": "original"})
    ctx.store.sends.put(original)
    outgoing.origin_snd_id = original.id
    await ctx.gate.submit(outgoing)
    detail = GateDetail.model_validate(gate_entry(ctx, outgoing.id).detail)
    sources = {item.label.info_class: set(item.sources) for item in detail.labels}
    assert sources["project_file"] == {"node_default", "delivery_read", "attachment", "session_extra", "origin_request"}
    assert sources["schedule"] == {"session_seen"}


@pytest.mark.asyncio
async def test_owner_approval_and_duplicate_keep_original_calculation_after_rule_changes(group_context):
    ctx, node = group_context
    ctx.runtime.deliver = AsyncMock(side_effect=lambda item: item)
    origin = delivery(ctx, node)
    outgoing = await ctx.gate.submit(request(node, origin))
    initial = GateDetail.model_validate(gate_entry(ctx, outgoing.id).detail)
    rule = ctx.store.rules.require("project_file")
    rule.min_level = 4
    ctx.store.rules.put(rule)
    await ctx.gate.answer(outgoing.verdict.ask_id, "同意", None, "console")
    approved = GateDetail.model_validate(gate_entry(ctx, outgoing.id, "E2").detail)
    assert approved.decision == "allow" and approved.checks == initial.checks
    assert "不重新检查" in approved.reason
    await ctx.gate.submit(ctx.store.sends.require(outgoing.id))
    repeated = GateDetail.model_validate(gate_entry(ctx, outgoing.id, "E4").detail)
    assert repeated.checks == initial.checks and "重复" in repeated.reason


@pytest.mark.asyncio
async def test_dry_run_and_review_relaxation_keep_the_actual_level_values(group_context):
    from hypo_agent.config.models import Question
    ctx, node = group_context
    ctx.config.current.gate.review_categories = ["project_file"]
    ctx.config.current.judges.questions["gate_review"] = Question(text="是否包含项目文件", options=["不含"], threshold=.9)
    ctx.judge.judge = AsyncMock(return_value=JudgeResult(choice="不含", confidence=.99, model="fake"))
    ctx.config.current.gate.dry_run = True
    outgoing = await ctx.gate.submit(request(node, delivery(ctx, node)))
    assert outgoing.status == "dry_run"
    detail = GateDetail.model_validate(gate_entry(ctx, outgoing.id).detail)
    assert detail.checks[0].reviewed_relaxation and detail.checks[0].result == "pass"
    assert detail.checks[0].recipient_level == 0 and detail.checks[0].required_level == 2
    dry = GateDetail.model_validate(gate_entry(ctx, outgoing.id, "E5").detail)
    assert "演习" in dry.reason and dry.checks == detail.checks
