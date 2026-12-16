import pytest
import yaml

from hypo_agent.schema import AgentError
from hypo_agent.seed.service import SeedService


def save(directory, file, data):
    directory.mkdir(exist_ok=True)
    (directory / file).write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")


def test_guide_fill_does_not_overwrite_and_interview_diff_lists_leaves(ctx, tmp_path):
    first, second = tmp_path / "fill", tmp_path / "override"
    identifier = "habits-a-teacher-merge"
    card = {"id": identifier, "applies_to": "all", "body": "原文", "title": "回执",
            "source_refs": ["interview:test"]}
    other = ctx.store.guides.list()[0]
    save(first, "guides.yaml", {"guides": [card, {
        "id": other.id, "applies_to": other.applies_to, "body": "别覆盖现有判断方式"}]})
    key = "parameters.followup.merge_window_minutes"
    values = {"summary": "新摘要", "parameters": {"followup": {
        "cross_conversation_merge": True, "merge_window_minutes": 15}}}
    save(second, "overrides.yaml", {"guides": {identifier: values}})
    service = SeedService(ctx.store)
    with pytest.raises(AgentError):
        service.apply(second, interview_overrides=True)
    assert len(service.apply(first, fill_only=True).added) == 1
    old = ctx.store.guides.require(identifier)
    assert old.body == "原文" and old.summary is None and old.parameters is None
    assert ctx.store.guides.require(other.id) == other
    diff, = service.diff(second, interview_overrides=True).conflicts
    assert {change.field for change in diff.fields} == {
        "summary", key, "parameters.followup.cross_conversation_merge"}
    service.apply(second, interview_overrides=True)
    after = ctx.store.guides.require(identifier)
    assert (after.body, after.title, after.applies_to, after.source_refs) == (
        old.body, old.title, old.applies_to, old.source_refs)
    assert after.version == old.version + 1 and after.summary == "新摘要"
    assert after.parameters.followup.merge_window_minutes == 15
    assert after.parameters.followup.cross_conversation_merge is True
    assert ctx.store.guides.history(identifier) == [old]
    assert not service.diff(second, interview_overrides=True).conflicts
    service.apply(first, fill_only=True)
    assert ctx.store.guides.require(identifier) == after
    save(second, "overrides.yaml", {"guides": {identifier: {
        "parameters": {"followup": {"merge_window_minutes": 60}}}}})
    diff, = service.diff(second, interview_overrides=True).conflicts
    assert [(c.field, c.current, c.file) for c in diff.fields] == [(key, 15, 60)]
    service.apply(second, interview_overrides=True)
    latest = ctx.store.guides.require(identifier)
    assert after.summary == latest.summary and latest.parameters.followup.cross_conversation_merge is True


@pytest.mark.parametrize("patch", [{"body": "改原文"}, {"title": "改标题"}, {"applies_to": "all"},
    {"source_refs": ["xxx"]}, {"parameters": {"followup": {"merge_window_minutes": True}}}])
def test_guide_overrides_reject_body_metadata_and_invalid_params(ctx, tmp_path, patch):
    old = ctx.store.guides.list()[0]
    save(tmp_path, "overrides.yaml", {"guides": {old.id: patch}})
    with pytest.raises(AgentError, match="未获准的字段"):
        SeedService(ctx.store).apply(tmp_path, interview_overrides=True)
    assert ctx.store.guides.require(old.id) == old
