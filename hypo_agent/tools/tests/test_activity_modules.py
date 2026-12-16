import pytest
from hypo_agent.schema import ToolInvocation, new_id
from hypo_agent.tools.audit import audit
from hypo_agent.runtime.tests.activity_support import activity_delivery, owner_tags


@pytest.mark.parametrize("kind,owner,module", [("director", True, "C1"), ("director", False, "C2"),
                                              ("manager", True, "D1"), ("chat", True, "D3")])
@pytest.mark.parametrize("blocked", [False, True])
def test_tool_activity_module_matches_caller_role_and_origin(ctx, kind, owner, module, blocked):
    node, delivery = activity_delivery(ctx, kind, owner)
    call = ToolInvocation(dlv_id=delivery.id, tool_call_id="module", name="capability.list", arguments={})
    entry = audit(ctx, delivery, node.id, call, error="未获准" if blocked else None)
    assert entry.module == module


@pytest.mark.parametrize("name,module", [("route.handoff", "C3"), ("worker.spawn", "C3"),
    ("task.open", "C3"), ("task.update", "C3"), ("task.close", "C3"),
    ("node.propose", "C4"), ("people.propose", "C4"), ("ask.answer", "C1")])
def test_director_coordination_organization_and_answer_override_origin(ctx, name, module):
    node, delivery = activity_delivery(ctx)
    call = ToolInvocation(dlv_id=delivery.id, tool_call_id="action", name=name, arguments={})
    assert audit(ctx, delivery, node.id, call).module == module


@pytest.mark.parametrize("owner,module", [(True, "C1"), (False, "C2")])
def test_note_activity_follows_origin_to_first_delivery_not_note_tags(ctx, owner, module):
    node, source = activity_delivery(ctx, owner=owner)
    middle = source.model_copy(update={"id": new_id("dlv"), "expect": "note", "origin_dlv_id": source.id,
                                       "tags": owner_tags(not owner)})
    latest = middle.model_copy(update={"id": new_id("dlv"), "origin_dlv_id": middle.id})
    ctx.store.deliveries.put(middle)
    ctx.store.deliveries.put(latest)
    call = ToolInvocation(dlv_id=latest.id, tool_call_id="note", name="capability.list", arguments={})
    assert audit(ctx, latest, node.id, call).module == module


@pytest.mark.parametrize("broken", ["missing", "cycle"])
def test_missing_or_cyclic_note_origin_is_not_assumed_to_be_owner(ctx, broken):
    node, delivery = activity_delivery(ctx, owner=True)
    delivery.expect = "note"
    delivery.origin_dlv_id = "dlv_missing" if broken == "missing" else delivery.id
    ctx.store.deliveries.put(delivery)
    call = ToolInvocation(dlv_id=delivery.id, tool_call_id="broken", name="capability.list", arguments={})
    assert audit(ctx, delivery, node.id, call).module == "C2"
