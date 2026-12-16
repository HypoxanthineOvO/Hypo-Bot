import shutil
import pytest
import yaml
from hypo_agent.config import ConfigManager
from hypo_agent.store import Store


@pytest.fixture
def manager(tmp_path):
    directory = tmp_path / "config"
    shutil.copytree("config", directory)
    store = Store(tmp_path / "data")
    config = ConfigManager(directory, store)
    yield config, directory, store
    store.close()


def latest_error(manager):
    config, _, store = manager
    assert not config.reload()
    assert config.version == 1
    entry = store.journal.list(trace_id="system")[-1]
    assert entry.action == "error" and entry.outcome == "failed"
    return entry


def test_summary_names_invalid_field_and_keeps_validator_detail(manager):
    _, directory, _ = manager
    path = directory / "routing.yaml"
    data = yaml.safe_load(path.read_text())
    data["direct_threshold"] = "not-a-number"
    path.write_text(yaml.safe_dump(data))
    entry = latest_error(manager)
    assert entry.summary == "配置没有换上，继续用旧的：routing.yaml 的 direct_threshold 这一项不对"
    assert "Input should be a valid number" in entry.detail["error"]
    assert "Input" not in entry.summary
    assert manager[0].current.routing.direct_threshold == .8


@pytest.mark.parametrize("count", [2, 3, 4])
def test_summary_limits_fields_and_shows_total(manager, count):
    _, directory, _ = manager
    path = directory / "routing.yaml"
    fields = ["direct_threshold", "needs_action_threshold", "about_owner_threshold", "candidate_limit"]
    data = yaml.safe_load(path.read_text())
    data.update({field: "invalid" for field in fields[:count]})
    path.write_text(yaml.safe_dump(data))
    entry = latest_error(manager)
    assert all(field in entry.summary for field in fields[:min(count, 3)])
    assert f"等 {count} 项不对" in entry.summary
    if count == 4:
        assert fields[-1] not in entry.summary and fields[-1] in entry.detail["error"]


def test_unstructured_errors_keep_diagnostics_out_of_summary(manager, monkeypatch):
    def invalid():
        raise ValueError("unexpected validation failure")
    monkeypatch.setattr(manager[0], "load", invalid)
    entry = latest_error(manager)
    assert entry.summary == "配置没有换上，继续用旧的：配置校验失败"
    assert entry.detail["error"] == "unexpected validation failure"


def test_yaml_summary_reports_the_line(manager):
    _, directory, _ = manager
    (directory / "routing.yaml").write_text("direct_threshold: 0.8\nrhythm: [1,\n")
    entry = latest_error(manager)
    assert entry.summary == "配置没有换上，继续用旧的：routing.yaml 第 3 行格式不对"
    assert "第 3 行" in entry.detail["error"]
