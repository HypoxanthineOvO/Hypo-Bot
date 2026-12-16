import pytest
from hypo_agent.schema import Label, ToolInvocation


async def propose(ctx, delivery, draft, key="node-protection", merge_into=None):
    node, current = delivery
    return await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=current.id,
        tool_call_id=key, name="node.propose", arguments={"kind": "node", "draft": draft,
            "merge_into": merge_into, "reason": "调整节点资料"}))


@pytest.mark.parametrize("field,value", [("kind", "chat"), ("base_labels", []),
    ("base_labels", [{"info_class": "chitchat"}]), ("places", [])])
async def test_node_sensitive_fields_apply_without_ask(ctx, active_delivery, field, value):
    card = ctx.store.nodes.require("nd_00000000000000000000000002")
    result = await propose(ctx, active_delivery, {"id": card.id, field: value, "scope": "新范围"})
    assert result["status"] == "applied" and not ctx.store.asks.list()
    saved = ctx.store.nodes.require(card.id)
    expected = [Label.model_validate(label).model_dump(mode="json") for label in value] if field == "base_labels" else value
    assert saved.model_dump(mode="json")[field] == expected and saved.scope == "新范围"


async def test_adding_labels_applies_without_ask(ctx, active_delivery):
    card = ctx.store.nodes.require("nd_00000000000000000000000002")
    added = Label(info_class="project_file", node_id=card.id)
    result = await propose(ctx, active_delivery, {"id": card.id, "base_labels": [
        *[label.model_dump() for label in card.base_labels], added.model_dump()]})
    assert result["status"] == "applied"
    assert added in ctx.store.nodes.require(card.id).base_labels
    assert not ctx.store.asks.list()


async def test_merge_with_place_migration_applies_without_ask(ctx, active_delivery):
    source = ctx.store.nodes.require("nd_00000000000000000000000002")
    target = ctx.store.nodes.require("nd_00000000000000000000000004")
    result = await propose(ctx, active_delivery, {"id": source.id}, merge_into=target.id)
    assert result["status"] == "applied" and not ctx.store.asks.list()
    merged = ctx.store.nodes.require(target.id)
    assert set(merged.places) == set(source.places + target.places)
    assert set(label.model_dump_json() for label in merged.base_labels) == set(
        label.model_dump_json() for label in source.base_labels + target.base_labels)
    assert ctx.store.nodes.require(source.id).state == "archived"
