import shutil
import yaml
from hypo_agent.config import ConfigManager
from hypo_agent.store import Store


def test_restart_keeps_version_and_errors_redact_inputs(tmp_path):
    directory = tmp_path / "config"
    shutil.copytree("config", directory)
    store = Store(tmp_path / "data")
    first = ConfigManager(directory, store)
    second = ConfigManager(directory, store)
    assert first.version == second.version == 1
    path = directory / "channels.yaml"
    data = yaml.safe_load(path.read_text())
    data["channels"][0]["seen_from"] = "sensitive-account-marker"
    path.write_text(yaml.safe_dump(data))
    assert not second.reload()
    error = store.journal.list()[-1]
    assert "channels.yaml" in error.detail["error"]
    assert "channels.0.seen_from" in error.detail["error"]
    assert "sensitive-account-marker" not in error.model_dump_json()
    store.close()
