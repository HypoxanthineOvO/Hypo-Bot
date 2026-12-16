import pytest
import yaml
from hypo_agent.fakes import FakeSessions
from hypo_agent.schema import AgentError, Delivery


def test_guide_note_matches_facts_type_and_resolves_full_guide(tmp_path):
    scripts = tmp_path / "sessions"
    scripts.mkdir()
    (scripts / "guide.yaml").write_text(yaml.safe_dump({"node": "*", "cases": [
        {"expect": "note", "facts_type": "guide_updated", "steps": [
            {"type": "text", "data": {"text": "$facts.guide.body", "guide": "$facts.guide"}}]},
        {"expect": "note", "steps": [{"type": "text", "data": {"text": "普通回告"}}]}]}, allow_unicode=True))
    fake = FakeSessions(tmp_path, tmp_path / "sessions.json")
    guide = {"id": "guide_new", "title": "项目进展", "body": "按阶段和时间回答。\n保留全文。",
             "source_refs": ["qt_1"], "version": 2}
    note = Delivery(id="dlv_note", trace_id="bat_guide", node_id="nd_guide", events=[],
                    expect="note", facts={"type": "guide_updated", "guide": guide})
    steps = fake.script({"name": "GPU 模拟器项目", "kind": "manager"}, note)
    assert fake.expand(steps[0]["data"], note) == {"text": guide["body"], "guide": guide}
    assert fake.expand("$facts.guide.source_refs.0", note) == "qt_1"
    assert fake.expand("$facts", note) == note.facts
    other = note.model_copy(update={"facts": {"type": "ask_answered"}})
    assert fake.script({"name": "主任", "kind": "director"}, other)[0]["data"]["text"] == "普通回告"
    for expression in ("$facts.guide.no_such_field", "$facts.guide.source_refs.-1", "$facts.guide.body.upper()"):
        with pytest.raises(AgentError, match="路径不存在"):
            fake.expand(expression, note)
