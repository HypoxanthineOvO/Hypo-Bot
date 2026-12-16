import shutil
import pytest
import yaml
from hypo_agent.config import ConfigManager
from hypo_agent.store import Store


@pytest.fixture
def recovery_case(tmp_path):
    directory = tmp_path / "config"
    shutil.copytree("config", directory)
    store = Store(tmp_path / "data")
    manager = ConfigManager(directory, store)
    path = directory / "routing.yaml"
    original = path.read_text()
    broken = yaml.safe_load(original)
    broken["direct_threshold"] = "not-a-number"
    path.write_text(yaml.safe_dump(broken))
    assert not manager.reload()
    assert store.journal.list(trace_id="system")[-1].outcome == "failed"
    yield manager, store, path, original
    store.close()


def test_restored_original_config_records_success_without_new_version(recovery_case):
    manager, store, path, original = recovery_case
    path.write_text(original)
    assert manager.reload()
    latest = store.journal.list(trace_id="system")[-1]
    assert latest.action == "config_change" and latest.outcome == "ok"
    assert latest.summary == "配置已恢复可用，仍是第 1 版"
    assert latest.config_version == manager.version == 1
    assert store.db.execute("SELECT COUNT(*) FROM config_versions").fetchone()[0] == 1
    count = len(store.journal.list(trace_id="system"))
    assert manager.reload()
    assert len(store.journal.list(trace_id="system")) == count


def test_changed_valid_config_after_failure_uses_normal_change_record(recovery_case):
    manager, store, path, original = recovery_case
    changed = yaml.safe_load(original)
    changed["direct_threshold"] = .95
    path.write_text(yaml.safe_dump(changed))
    assert manager.reload() and manager.version == 2
    latest = store.journal.list(trace_id="system")[-1]
    assert latest.summary == "配置已换为第 2 版" and latest.outcome == "ok"
    count = len(store.journal.list(trace_id="system"))
    assert manager.reload()
    assert len(store.journal.list(trace_id="system")) == count
