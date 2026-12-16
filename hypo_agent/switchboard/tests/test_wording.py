import pytest
from hypo_agent.switchboard.wording import join_summary
from .helpers import accept, mock_effects, pump


@pytest.mark.parametrize("parts,expected", [
    (("归到", "GPU 模拟器项目"), "归到 GPU 模拟器项目"),
    (("直达", "2026 项目"), "直达 2026 项目"),
    (("认出发言人是", "Alice"), "认出发言人是 Alice"),
    (("归到", "想法"), "归到想法"),
    (("认出发言人是", "小王"), "认出发言人是小王"),
    (("交给", "GPU", "处理"), "交给 GPU 处理"),
    (("在", "3D 项目群", "收到了消息"), "在 3D 项目群收到了消息"),
    (("归到 ", "GPU 项目", "，按场所绑定"), "归到 GPU 项目，按场所绑定"),
    (("归到", "GPU 项目", "，把握 90%"), "归到 GPU 项目，把握 90%"),
])
def test_join_summary_adds_only_required_boundary_spaces(parts, expected):
    assert join_summary(*parts) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [True, False])
@pytest.mark.parametrize("person_name,node_name,person_prefix,node_prefix", [
    ("Alice", "GPU 模拟器项目", "认出发言人是 Alice", "归到 GPU 模拟器项目"),
    ("007", "2026 项目", "认出发言人是 007", "归到 2026 项目"),
    ("小王", "项目组", "认出发言人是小王", "归到项目组"),
])
async def test_person_and_bound_or_judged_node_summaries(ctx, bound, person_name, node_name,
                                                       person_prefix, node_prefix):
    mock_effects(ctx)
    person = ctx.store.persons.require("ps_00000000000000000000000002")
    person.name = person_name
    ctx.store.persons.put(person)
    node = ctx.store.nodes.require("nd_00000000000000000000000002")
    node.name = node_name
    ctx.store.nodes.put(node)
    ctx.config.current.judges.categories["question"] = "API 提问"
    batch = await pump(ctx, await accept(ctx, place="project-group" if bound else "unbound-group"))
    rows = ctx.store.journal.list(trace_id=batch.id)
    lookup = next(j for j in rows if j.module == "B1")
    assert lookup.summary == "认人结果" and lookup.detail["person"]["name"] == person_name
    b3 = [j for j in rows if j.module == "B3" and j.action == "route"]
    assert len(b3) == 1 and b3[0].detail["target"]["name"] == node_name
    assert b3[0].summary == ("场所绑定" if bound else "归属结果")
    b2 = [j for j in rows if j.module == "B2"]
    assert len(b2) == 4 and any(j.detail["choice"] == "question" for j in b2)
    assert all("把握" not in j.summary for j in b2)
