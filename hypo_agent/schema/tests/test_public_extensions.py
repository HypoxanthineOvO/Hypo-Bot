import pytest
from pydantic import ValidationError
from hypo_agent.schema import (RawContent, Content, TraceSummary, Batch, now,
                               OverviewResponse, DigestResponse, ScheduleState)
from hypo_agent.config.models import JudgesConfig


def test_raw_attachment_paths_and_text_compatibility():
    raw = RawContent(type="file", path="sim_qq/example.txt", name="样例.txt", mime="text/plain", size=3)
    assert raw.model_dump()["path"] == "sim_qq/example.txt"
    assert RawContent.model_validate(Content(type="text", text="你好")).model_dump() == {"type": "text", "text": "你好"}
    for path in ("/absolute.txt", "../outside.txt", "sim_qq/../../outside.txt"):
        with pytest.raises(ValidationError):
            RawContent(type="file", path=path)
    with pytest.raises(ValidationError):
        Content(type="file", path="sim_qq/example.txt")


def test_console_extensions_keep_old_constructors_compatible():
    batch = Batch(id="bat_test", place_key="internal", event_ids=[], opened_at=now(), status="done")
    summary = TraceSummary(batch=batch, summary="完成", last_at=now(), outcomes=[], node_ids=[], person_ids=[])
    assert not summary.steps and not summary.has_open_asks and not summary.person_names
    assert summary.place_name == summary.category_name == ""
    overview = OverviewResponse(modules=[], adapters=[], runtime={"id": "fake", "name": "底座", "ok": True,
        "detail": "正常"}, config_version=1, system_journal=[])
    assert overview.judge is None
    assert DigestResponse(items=[], text="").asks == []
    assert ScheduleState(id="timer", next_at=now()).cron is None


def test_decisions_connection_options_are_optional():
    config = JudgesConfig(categories={"chat": "闲聊"}, questions={})
    assert config.implementation == "fake" and config.timeout_s == 30
    with pytest.raises(ValidationError):
        JudgesConfig(categories={}, questions={}, api_key_env="not-an-env-name")
