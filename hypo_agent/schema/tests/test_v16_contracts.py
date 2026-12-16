import inspect
from typing import get_type_hints
import pytest
from pydantic import ValidationError
from hypo_agent import schema as s
from hypo_agent.config.runtime import RuntimeConfig
from hypo_agent.core.ports import ArchivePort


def test_guide_defaults_and_pending_write_contract():
    guide = s.Guide(id="gd", applies_to="all", body="原判断方式", confirmed_at=s.now(), version=1)
    assert guide.title == "" and guide.source_refs == []
    args = s.ArchiveWriteArgs(kind="guide", data={"title": "新判断方式", "body": "新版"}, source_refs=["evt_owner"])
    assert args.kind == "guide"
    with pytest.raises(ValidationError):
        s.ArchiveWriteArgs(kind="guide", data={}, source_refs=[])
    assert s.ArchiveWriteResult(id="gd", version=1).status == "applied"
    result = s.ArchiveWriteResult(id="gd", version=2, status="waiting_ask", ask_id="ask_guide")
    assert result.ask_id == "ask_guide"
    signature = inspect.signature(ArchivePort.write)
    assert signature.parameters["ask_id"].kind == inspect.Parameter.KEYWORD_ONLY
    assert signature.parameters["notify"].default is True
    assert get_type_hints(ArchivePort.write)["return"] is s.ArchiveWriteResult


def test_change_survives_all_ask_console_wrappers():
    change = s.AskChange(subject="判断方式", before="旧正文", after="新正文")
    args = s.AskOwnerArgs(question="是否修改", context=s.AskContext(who="本人", where="对话", quote="改一下", guess="需要确认"),
                          options=["同意", "拒绝"], change=change)
    ask = s.Ask(id="ask_guide", code=1, trace_id="bat", from_node="nd", expires_at=s.now(), **args.model_dump())
    assert s.AsksResponse.model_validate_json(s.AsksResponse(items=[ask]).model_dump_json()).items[0].change == change
    assert s.AnswerResponse(ask=ask).ask.change.after == "新正文"
    assert s.Ask.model_fields["change"].default is None


def test_architecture_layout_keeps_chinese_values_and_impl_distinct():
    config = RuntimeConfig(console_token="local")
    assert config.modules_path == "architecture/modules.yaml"
    module = s.ArchitectureModule(id="D5", name="底座", type="code", nature="可插拔", program="底座",
        config_driven="是", group_id="D", status="进行中", span=2,
        health=s.ModuleHealth(id="D5", name="底座", processed=3, failures=1, ok=False),
        impl="fake", impl_detail="会话用的是脚本假实现")
    response = s.ArchitectureResponse(title="架构", groups=[s.ArchitectureGroup(id="D", name="各部门", column="中", columns=4)],
        modules=[module], edges=[s.ArchitectureEdge(source="C", target="D", path="向下")], roles=[])
    restored = s.ArchitectureResponse.model_validate_json(response.model_dump_json())
    assert restored.modules[0].span == 2 and restored.groups[0].columns == 4
    assert restored.modules[0].config_driven == "是" and restored.modules[0].impl == "fake"
