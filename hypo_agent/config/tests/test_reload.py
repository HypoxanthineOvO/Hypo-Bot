import asyncio
import json
import shutil
from contextlib import closing
from pathlib import Path
import pytest
import yaml
from hypo_agent.store import Store
from hypo_agent.config import ConfigManager


def test_loads_legacy_vault_provider_from_stored_snapshot(tmp_path):
    directory = tmp_path / "config"
    shutil.copytree("config", directory)
    with closing(Store(tmp_path / "data")) as store:
        initial = ConfigManager(directory, store)
        legacy = initial.current.model_dump(mode="json")
        legacy["executors"]["vault_provider"] = "keepassxc_bridge"
        stored = json.dumps(legacy)
        store.db.execute("INSERT INTO config_versions VALUES (?, ?)", (91, stored))

        (directory / "executors.yaml").write_text("vault_provider: passbridge\n")
        manager = ConfigManager(directory, store)

        assert manager.version == 91
        assert manager.at(91).executors.vault_provider == "passbridge"
        assert manager.current.model_dump()["executors"]["vault_provider"] == "passbridge"
        assert store.db.execute("SELECT data FROM config_versions WHERE version = 91").fetchone()[0] == stored


@pytest.mark.asyncio
async def test_watch_accepts_valid_rejects_invalid(tmp_path):
    directory = tmp_path / "config"
    shutil.copytree(Path("config"), directory)
    store = Store(tmp_path / "data")
    cfg = ConfigManager(directory, store)
    watcher = asyncio.create_task(cfg.watch())
    await asyncio.sleep(.15)
    path = directory / "routing.yaml"
    original = path.read_text()
    data = yaml.safe_load(original)
    data["direct_threshold"] = .95
    path.write_text(yaml.safe_dump(data, allow_unicode=True))
    for _ in range(50):
        if cfg.version == 2:
            break
        await asyncio.sleep(.05)
    assert cfg.current.routing.direct_threshold == .95
    data["direct_threshold"] = 5
    path.write_text(yaml.safe_dump(data))
    for _ in range(50):
        if any(j.action == "error" for j in store.journal.list()):
            break
        await asyncio.sleep(.05)
    assert cfg.version == 2
    assert cfg.current.routing.direct_threshold == .95
    errors = [j for j in store.journal.list() if j.action == "error"]
    assert errors and "routing.yaml" in errors[-1].detail["error"]
    data["direct_threshold"] = .95
    path.write_text(yaml.safe_dump(data))
    for _ in range(50):
        if store.journal.list(trace_id="system")[-1].outcome == "ok":
            break
        await asyncio.sleep(.05)
    recovered = store.journal.list(trace_id="system")[-1]
    assert recovered.action == "config_change" and recovered.outcome == "ok"
    assert recovered.summary == "配置已恢复可用，仍是第 2 版"
    assert cfg.version == 2
    watcher.cancel()
    with pytest.raises(asyncio.CancelledError):
        await watcher
    store.close()
