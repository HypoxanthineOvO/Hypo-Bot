import inspect
from typing import Literal, get_type_hints
from hypo_agent.core.ports import RuntimePort, JudgePort, GatePort, ToolsPort
from hypo_agent.schema import Batch, JudgeResult


def test_v15_runtime_cancel_and_settle_contracts():
    assert get_type_hints(RuntimePort).get("tools_via") == Literal["mcp", "events"]
    assert inspect.iscoroutinefunction(RuntimePort.cancel)
    assert get_type_hints(RuntimePort.cancel)["return"] == Literal["cancelled", "not_running", "unsupported"]
    assert list(inspect.signature(RuntimePort.cancel).parameters) == ["self", "session_ref", "dlv_id"]
    assert inspect.iscoroutinefunction(RuntimePort.settle_batch)
    assert get_type_hints(RuntimePort.settle_batch)["return"] == Batch | None


def test_v15_judge_many_and_gate_contracts():
    assert inspect.iscoroutinefunction(JudgePort.judge_many)
    assert get_type_hints(JudgePort.judge_many)["return"] == dict[str, JudgeResult]
    assert list(inspect.signature(JudgePort.judge_many).parameters) == ["self", "question_ids", "inputs"]
    assert inspect.iscoroutinefunction(GatePort.close_delivery_asks)
    assert list(inspect.signature(GatePort.close_delivery_asks).parameters) == ["self", "dlv_id", "reason"]
    assert not inspect.iscoroutinefunction(GatePort.resolve_topic)
    assert get_type_hints(GatePort.resolve_topic)["return"] == str | None


def test_node_token_revocation_is_synchronous_public_contract():
    assert not inspect.iscoroutinefunction(ToolsPort.revoke_node_token)
    assert list(inspect.signature(ToolsPort.revoke_node_token).parameters) == ["self", "node_id"]
    assert get_type_hints(ToolsPort.revoke_node_token) == {"node_id": str, "return": type(None)}
