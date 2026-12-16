from pathlib import Path

import pytest

from hypo_agent.nodes.instructions import render_instructions
from hypo_agent.nodes.prompts import load_prompts
from hypo_agent.schema import NodeCard


@pytest.mark.parametrize("kind", ["director", "manager", "chat"])
def test_external_prompts_and_section_fallback(tmp_path, kind):
    (tmp_path / "identity.md").write_text("可配置身份", encoding="utf-8")
    (tmp_path / "style.md").write_text(" ", encoding="utf-8")
    (tmp_path / f"{kind}.md").write_text("角色专项说明", encoding="utf-8")
    (tmp_path / "worker_rules.md").write_text("执行器规则", encoding="utf-8")
    node = NodeCard(id="nd_test", name="测试", kind=kind, scope="测试")
    text = render_instructions(node, ["已登记的指南"], tmp_path)
    assert "可配置身份" in text and "角色专项说明" in text and "已登记的指南" in text
    assert "先说结论" in text and "tags.route.reason_code" in text
    assert ("执行器规则" in text) == (kind != "chat")
    for contract in ("origin_snd_id", "outbox.send", "archive.read"):
        assert contract in text


def test_missing_prompt_directory_and_recap_override(tmp_path):
    assert load_prompts(tmp_path / "missing") == load_prompts(None)
    (tmp_path / "recap.md").write_text("复盘偏好", encoding="utf-8")
    assert load_prompts(tmp_path)["recap"] == "复盘偏好"


@pytest.mark.parametrize("absolute", [False, True])
def test_bootstrap_reads_configured_prompt_directory(ctx, tmp_path, absolute):
    directory = tmp_path / "custom"
    directory.mkdir()
    (directory / "style.md").write_text("从指定的目录加载", encoding="utf-8")
    if not absolute:
        directory = ctx.config.directory / "custom"
        directory.mkdir()
        (directory / "style.md").write_text("从指定的目录加载", encoding="utf-8")
    ctx.config.current.runtime.prompts_dir = str(directory if absolute else Path(directory.name))
    assert "从指定的目录加载" in ctx.nodes.bootstrap(ctx.nodes.director()).instructions
