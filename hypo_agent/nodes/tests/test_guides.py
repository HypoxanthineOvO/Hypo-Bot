from types import SimpleNamespace

import pytest

from hypo_agent.nodes import build, guide_text
from hypo_agent.runtime.pi import PiSessions
from hypo_agent.schema import ArchiveWriteArgs, Content, Event, Guide, NodeCard, guide_scopes, new_id


@pytest.mark.parametrize(("legacy", "expected"), [
    ("all", "global"), ("global", "global"), ("nd_old", "node:nd_old"),
    ("place:qq:group", "place:qq:group"),
])
def test_guide_scopes_read_legacy_json(legacy, expected):
    guide = Guide.model_validate_json(
        f'{{"id":"legacy","applies_to":"{legacy}","body":"规则","confirmed_at":"2026-12-06T00:00:00Z","version":1}}')
    assert guide.scopes == []
    assert guide_scopes(guide) == (expected,)


def test_guide_scopes_prefer_explicit_scopes_and_normalize_aliases(ctx):
    guide = Guide(id="explicit", applies_to="nd_legacy", body="规则", confirmed_at=ctx.now(), version=1,
        scopes=[" all ", "global", "nd_current", "node:nd_current", "place:qq:group", "tag:AI", "person:ps_a"])
    assert guide_scopes(guide) == ("global", "node:nd_current", "place:qq:group", "tag:ai", "person:ps_a")
    guide = Guide(id="default", body="规则", confirmed_at=ctx.now(), version=1)
    assert guide.applies_to == "all" and guide_scopes(guide) == ("global",)


def test_guide_selection_includes_all_and_current_node_only(ctx):
    director = ctx.nodes.director()
    for identifier, target, body in [
        ("test-all", "all", "所有节点适用的判断方式"),
        ("test-director", director.id, "仅主任适用的判断方式"),
        ("test-other", "nd_other", "其他节点的判断方式"),
    ]:
        ctx.store.guides.put(Guide(id=identifier, applies_to=target, body=body,
                                  confirmed_at=ctx.now(), version=1))
    bootstrap = ctx.nodes.bootstrap(director)
    assert "所有节点适用的判断方式" in bootstrap.guides
    assert "仅主任适用的判断方式" in bootstrap.guides
    assert "其他节点的判断方式" not in bootstrap.guides
    assert "其他节点的判断方式" not in bootstrap.instructions
    assert all(body in bootstrap.instructions for body in bootstrap.guides)
    project = next(n for n in ctx.store.nodes.list() if n.name == "GPU 模拟器项目")
    assert "仅主任适用的判断方式" not in ctx.nodes.bootstrap(project).guides


def test_bootstrap_uses_static_layers_and_omits_dynamic_only_guides(ctx):
    node = ctx.nodes.director()
    for identifier, scopes in [
        ("test-node", [f"node:{node.id}", "person:ps_a"]),
        ("test-global", ["global"]),
        ("test-place", ["place:qq:group"]),
        ("test-tag", ["tag:AI"]),
        ("test-person", ["person:ps_a"]),
    ]:
        ctx.store.guides.put(Guide(id=identifier, scopes=scopes, body=identifier,
                                  confirmed_at=ctx.now(), version=1))
    bootstrap = ctx.nodes.bootstrap(node)
    assert [body for body in bootstrap.guides if body.startswith("test-")] == ["test-global", "test-node"]
    assert all(body not in bootstrap.instructions for body in ("test-place", "test-tag", "test-person"))


def test_long_guide_example_only_update_preserves_bootstrap_and_pi_fingerprint(ctx):
    node = ctx.nodes.director()
    guide = ctx.store.guides.put(Guide(id="long-guide", title="简短提示", body="详细例子。" * 90,
        confirmed_at=ctx.now(), version=1, parameters={"reply_rules": ["先确认权限。"]}))
    ctx.config.current.runtime.models[node.kind] = "test/model"
    sessions = PiSessions(ctx, http=ctx.http)
    before = ctx.nodes.bootstrap(node)
    ctx.store.guides.put(guide.model_copy(update={"body": guide.body + "新增例子。", "version": 2}))
    after = ctx.nodes.bootstrap(node)
    assert "guide:long-guide" in after.instructions and "先确认权限。" in after.instructions
    assert guide.body not in after.instructions
    assert sessions._spec(node, before)["bootstrap_fingerprint"] == sessions._spec(node, after)["bootstrap_fingerprint"]


async def test_owner_guide_body_update_changes_instructions_and_pi_fingerprint(ctx, active_delivery):
    node, delivery = active_delivery
    guide = ctx.store.guides.put(Guide(id="test-body", title="汇报时间", applies_to="all",
        body="早上汇报，紧急事项除外。", summary="定时汇报", confirmed_at=ctx.now(), version=1,
        parameters={"interrupt": {"night_urgent": "immediate"}}))
    ctx.config.current.runtime.models[node.kind] = "test/model"
    sessions = PiSessions(ctx, http=ctx.http)
    before = ctx.nodes.bootstrap(node)
    assert guide_text(guide) == '汇报时间（test-body）\n早上汇报，紧急事项除外。\n{"interrupt":{"night_urgent":"immediate"}}'
    assert guide_text(guide) in before.instructions
    fingerprint = sessions._spec(node, before)["bootstrap_fingerprint"]

    body = "晚上汇报，紧急事项除外。"
    event = ctx.store.events.put(Event(id=new_id("evt"), kind="message", dedup_key="guide:test:body",
        channel_id="console", bat_id=delivery.trace_id, occurred_at=ctx.now(), received_at=ctx.now(),
        sender={"account": "owner", "display_name": "主人"},
        content=[Content(type="text", text=f"以后都这样：{body}")]))
    delivery.events = [event]
    ctx.store.deliveries.put(delivery)
    result = await ctx.archive.write(ArchiveWriteArgs(kind="guide", data={"id": guide.id, "body": body},
        source_refs=[event.id]), node.id, delivery.trace_id, delivery_id=delivery.id, notify=False)
    assert result.status == "applied" and result.version == 2
    updated = ctx.store.guides.require(guide.id)
    assert updated.summary == guide.summary and updated.parameters == guide.parameters
    after = ctx.nodes.bootstrap(node)
    assert guide_text(guide) not in after.instructions
    assert guide_text(updated) in after.instructions and body in guide_text(updated)
    assert sessions._spec(node, after)["bootstrap_fingerprint"] != fingerprint


def test_bootstrap_without_guides_uses_plain_fallback(ctx):
    node = NodeCard(id="nd_test", name="空节点", kind="manager", scope="测试")
    service = build(SimpleNamespace(config=ctx.config, store=SimpleNamespace(
        guides=SimpleNamespace(list=lambda **_: []))))
    bootstrap = service.bootstrap(node)
    assert bootstrap.guides == []
    assert "按节点职责和通用原则直接推进" in bootstrap.instructions


def test_director_is_unique_in_seed(ctx):
    directors = [n for n in ctx.store.nodes.list() if n.kind == "director"]
    assert len(directors) == 1
    assert ctx.nodes.director() == directors[0]


@pytest.mark.parametrize("count", [0, 2])
def test_director_rejects_missing_or_duplicate_nodes(count):
    nodes = [NodeCard(id=f"nd_{i}", name="主任", kind="director", scope="统筹")
             for i in range(count)]
    service = build(SimpleNamespace(store=SimpleNamespace(
        nodes=SimpleNamespace(list=lambda: nodes))))
    with pytest.raises(ValueError, match="必须恰有一个主任节点"):
        service.director()
