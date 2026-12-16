import pytest
from pydantic import ValidationError
from hypo_agent import schema as s


def test_route_rules_are_compatible_and_lists_not_shared():
    old = s.RouteDetail(rule_number=2, rule_text="已命中的规则")
    other = s.RouteDetail()
    assert old.rules == []
    old.rules.append(s.RouteRule(number=2, text="已命中的规则", matched=True))
    assert other.rules == []
    assert s.RouteDetail.model_validate_json(old.model_dump_json()).rules[0].matched


def test_capability_full_result_preserves_nested_values_and_old_summary():
    old = s.CapabilityDetail(capability={"id":"cap"}, arguments={}, status="ok", result_summary="完成")
    assert old.result is None
    old.result = {"items":[{"title":"完整返回", "count":2}], "extra":{"ready":True}}
    restored = s.CapabilityDetail.model_validate_json(old.model_dump_json())
    assert restored.result == old.result and restored.result_summary == "完成"


def test_session_output_has_explicit_source_not_inferred_defaults():
    unknown = s.SessionOutputDetail()
    assert unknown.kind == "session_output" and unknown.impl is None
    assert unknown.type is unknown.seq is unknown.text is unknown.backend is None
    item = s.SessionOutputDetail(type="text", seq=3, text="脚本输出", impl="fake", backend="fake")
    assert s.SessionOutputDetail.model_validate_json(item.model_dump_json()) == item
    real = item.model_copy(update={"impl":"real", "backend":"pi"})
    assert real.impl == "real"
    with pytest.raises(ValidationError):
        s.SessionOutputDetail(seq=0)


def test_send_kind_and_gate_scope_keep_legacy_defaults():
    message = s.SendDetail(attempt=1, round=1, status="sent")
    assert message.channel_kind is None
    message.channel_kind = "simulated"
    calculation = s.GateLevelCalculation(result=1, explanation="场所与发言人取小")
    assert calculation.scope is None
    calculation.scope = "node"
    assert s.GateLevelCalculation.model_validate_json(calculation.model_dump_json()).scope == "node"


def test_skipped_is_optional_nonnegative_and_architecture_reuses_health():
    health = s.ModuleHealth(id="A3", name="信箱", processed=4, failures=1, ok=False)
    assert health.skipped == 0
    health.skipped = 2
    module = s.ArchitectureModule(id="A3", name="信箱", type="store", nature="核心", program="盘上数据",
        config_driven="否", group_id="A", status="完成", health=health, impl_detail="持久存储")
    assert module.health.skipped == 2 and module.impl_detail == "持久存储"
    with pytest.raises(ValidationError):
        health.skipped = -1
    assert s.ArchitectureModule.model_fields["impl_detail"].default == ""
