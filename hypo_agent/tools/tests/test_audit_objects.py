import re
import pytest
from hypo_agent.schema import AskOwnerArgs, Task, ToolInvocation
from hypo_agent.tools.audit import audit

CASES = [
    ("archive.search", {"query": "GPU"}, "查了档案：GPU"),
    ("archive.read", {"id": "obj_00000000000000000000000001"}, "读了档案：GPU 模拟器"),
    ("archive.write", {"kind": "object", "data": {"title": "研究GPU"}}, "保存了档案：研究 GPU"),
    ("capability.list", {"query": "项目"}, "查看了可用能力列表：项目"),
    ("capability.call", {"capability_id": "project.sessions.recent"}, "调用能力：查询项目进展"),
    ("outbox.send", {"target": {"owner_tier": "info"}}, "发给你本人（信息档）"),
    ("ask.owner", {"question": "更新GPU吗"}, "向你请示：更新 GPU 吗"),
    ("task.open", {"title": "校准GPU"}, "登记了一个任务：校准 GPU"),
    ("task.update", {"tsk_id": "tsk_audit"}, "更新了任务进展：GPU 校准 2"),
    ("task.close", {"tsk_id": "tsk_audit"}, "结束了任务：GPU 校准 2"),
    ("route.handoff", {"node_id": "nd_00000000000000000000000002"}, "转给 GPU 模拟器项目"),
    ("worker.spawn", {"title": "校准GPU"}, "登记了一项员工任务：校准 GPU"),
    ("node.propose", {"kind": "node", "draft": {"name": "项目A"}}, "提议调整节点：项目 A"),
    ("people.propose", {"draft": {"name": "同事B"}}, "提议调整花名册：同事 B"),
    ("ask.answer", {"ask_id": "ask_audit", "choice": "同意"}, "记录了你对“更新项目吗”的答复：同意"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("name,arguments,expected", CASES)
async def test_all_tool_summaries_include_readable_objects(ctx, active_delivery, name, arguments, expected):
    node, delivery = active_delivery
    node.name = "GPU助手2"
    ctx.store.nodes.put(node)
    ctx.store.tasks.put(Task(id="tsk_audit", trace_id=delivery.trace_id, owner_node=node.id,
        title="GPU校准2", brief="测试", status="running", updated_at=ctx.now()))
    await ctx.gate.ask(delivery.trace_id, node.id, AskOwnerArgs(question="更新项目吗",
        context={"who": "主任", "where": "测试", "quote": "待办", "guess": "需确认"},
        options=["同意", "拒绝"]), ask_id="ask_audit", notify=False)
    call = ToolInvocation(dlv_id=delivery.id, tool_call_id="object-name", name=name, arguments=arguments)
    entry = audit(ctx, delivery, node.id, call)
    assert entry.summary.startswith("GPU 助手 2") and expected in entry.summary
    assert name not in entry.summary
    assert not re.search(r"\b(?:nd|tsk|ask|obj)_", entry.summary)
    assert not re.search(r"[\u3400-\u9fff][A-Za-z0-9]|[A-Za-z0-9][\u3400-\u9fff]", entry.summary)


@pytest.mark.parametrize("tier,label", [("info", "信息档"), ("important", "重要档"), ("nightly", "晚间汇总档")])
def test_owner_notification_summary_names_tier(ctx, active_delivery, tier, label):
    node, delivery = active_delivery
    call = ToolInvocation(dlv_id=delivery.id, tool_call_id="owner-tier", name="outbox.send",
                          arguments={"target": {"owner_tier": tier}})
    assert f"发给你本人（{label}）" in audit(ctx, delivery, node.id, call).summary


def test_untitled_quote_uses_type_instead_of_internal_id(ctx, active_delivery):
    node, delivery = active_delivery
    call = ToolInvocation(dlv_id=delivery.id, tool_call_id="quote", name="archive.read",
                          arguments={"id": "qt_00000000000000000000000001"})
    entry = audit(ctx, delivery, node.id, call)
    assert "读了档案：原话" in entry.summary and "qt_" not in entry.summary
