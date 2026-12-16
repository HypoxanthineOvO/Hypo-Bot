import pytest

from hypo_agent.schema import Quote, ToolInvocation


@pytest.fixture
def guide_proposal(ctx, active_delivery):
    node, delivery = active_delivery
    node.session_ref = "fixture-guide-session"
    ctx.store.nodes.put(node)
    source = Quote(id="qt_owner_original", speaker=ctx.owner().id, text="以后按阶段说明进展。",
                   event_id="evt_guide", at=ctx.now())
    ctx.store.quotes.put(source)
    old = ctx.store.guides.list()[0]
    invocation = ToolInvocation(dlv_id=delivery.id, tool_call_id="guide-change", name="archive.write",
        arguments={"kind": "guide", "data": {"id": old.id, "title": "GPU项目判断方式",
        "applies_to": node.id, "body": "按阶段、状态和时间说明进展。"}, "source_refs": [source.id]})
    return node, delivery, invocation, old
