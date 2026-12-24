import asyncio
import json
import shutil
from contextlib import closing
from pathlib import Path
import pytest
import yaml
from hypo_agent.store import Store
from hypo_agent.config import ConfigManager, MAX_IN_MEMORY_SNAPSHOTS, REDACTED_PLACEHOLDER
from hypo_agent.config.errors import ConfigLoadError


def test_legacy_stored_snapshot_with_different_vault_provider_is_preserved_and_not_revalidated(tmp_path):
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
        restarted = ConfigManager(directory, store)

        assert manager.version == 92
        assert restarted.version == 92
        assert manager.current.executors.vault_provider == "passbridge"
        assert manager.at(91).executors.vault_provider == "passbridge"
        assert manager.at(1).executors.vault_provider == "passbridge"
        assert store.db.execute("SELECT data FROM config_versions WHERE version = 91").fetchone()[0] == stored


def test_startup_ignores_corrupt_retired_and_future_history_rows(tmp_path):
    directory = tmp_path / "config"
    shutil.copytree("config", directory)
    with closing(Store(tmp_path / "data")) as store:
        initial = ConfigManager(directory, store)
        base = initial.current.model_dump(mode="json")

        future = json.loads(json.dumps(base))
        future["future_section"] = {"enabled": True}
        future["runtime"]["future_flag"] = "vnext"

        retired = json.loads(json.dumps(base))
        retired["gate"]["works_auto_allow"] = True
        retired["runtime"]["dsh_slots"] = 4
        retired["runtime"]["backend"] = "dsh"

        store.db.execute("INSERT INTO config_versions VALUES (?, ?)", (2, json.dumps(retired)))
        store.db.execute("INSERT INTO config_versions VALUES (?, ?)", (3, "{corrupt-json"))
        store.db.execute("INSERT INTO config_versions VALUES (?, ?)", (4, json.dumps(future)))

        # Latest row has future unknown field: startup succeeds and bumps once.
        first = ConfigManager(directory, store)
        assert first.version == 5
        assert first.at(1) is first.current
        assert first.at(3) is first.current
        assert first.at(4) is first.current

        # Second restart with no config change keeps version stable.
        second = ConfigManager(directory, store)
        assert second.version == 5

        # Even if the latest row itself is corrupt JSON, startup still succeeds.
        store.db.execute("INSERT INTO config_versions VALUES (?, ?)", (6, "{also-corrupt"))
        third = ConfigManager(directory, store)
        assert third.version == 7
        assert third.at(6) is third.current
        fourth = ConfigManager(directory, store)
        assert fourth.version == 7


def test_live_yaml_unknown_field_is_still_rejected(tmp_path):
    directory = tmp_path / "config"
    shutil.copytree("config", directory)
    with closing(Store(tmp_path / "data")) as store:
        manager = ConfigManager(directory, store)
        old_version = manager.version
        old_snapshot = manager.current
        path = directory / "routing.yaml"
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data["unknown_typo_field"] = True
        path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

        with pytest.raises(ConfigLoadError) as exc_info:
            manager.load()
        assert "routing.yaml" in str(exc_info.value)
        assert "unknown_typo_field" in str(exc_info.value)
        assert "Extra inputs are not permitted" in str(exc_info.value)

        assert manager.reload() is False
        assert manager.version == old_version
        assert manager.current is old_snapshot


def test_in_memory_snapshots_preserve_hot_reload_and_cap_history(tmp_path):
    directory = tmp_path / "config"
    shutil.copytree("config", directory)
    with closing(Store(tmp_path / "data")) as store:
        first = ConfigManager(directory, store)
        store.db.execute(
            "INSERT INTO config_versions VALUES (?, ?)",
            (10, json.dumps(first.current.model_dump(mode="json"))),
        )
        manager = ConfigManager(directory, store)
        start_version = manager.version
        assert start_version == 10
        start_snapshot = manager.current

        # Pre-restart historical version falls back to current.
        assert manager.at(1) is start_snapshot

        path = directory / "routing.yaml"
        base = yaml.safe_load(path.read_text(encoding="utf-8"))
        for step in range(1, MAX_IN_MEMORY_SNAPSHOTS + 3):
            updated = dict(base)
            updated["direct_threshold"] = round(0.5 + step * 0.01, 2)
            path.write_text(yaml.safe_dump(updated, allow_unicode=True), encoding="utf-8")
            assert manager.reload() is True

        assert len(manager.snapshots) == MAX_IN_MEMORY_SNAPSHOTS
        # Evicted version falls back to current without KeyError.
        assert manager.at(start_version) is manager.current
        # Recent in-process version still returns its own snapshot.
        prev_version = manager.version - 1
        assert manager.at(prev_version) is not manager.current
        assert manager.at(prev_version).routing.direct_threshold == round(
            0.5 + (MAX_IN_MEMORY_SNAPSHOTS + 1) * 0.01, 2
        )


def test_config_versions_redacts_secrets_and_keeps_timeline_fields(tmp_path):
    directory = tmp_path / "config"
    shutil.copytree("config", directory)

    runtime_path = directory / "runtime.yaml"
    runtime_data = yaml.safe_load(runtime_path.read_text(encoding="utf-8"))
    runtime_data["console_token"] = "plain-console-secret-987654"
    runtime_path.write_text(yaml.safe_dump(runtime_data, allow_unicode=True), encoding="utf-8")

    channels_path = directory / "channels.yaml"
    channels_data = yaml.safe_load(channels_path.read_text(encoding="utf-8"))
    channels_data["channels"][0]["token"] = "plain-channel-secret-123456"
    channels_path.write_text(yaml.safe_dump(channels_data, allow_unicode=True), encoding="utf-8")

    gate_path = directory / "gate.yaml"
    gate_data = yaml.safe_load(gate_path.read_text(encoding="utf-8"))
    gate_data["owner_private_places"] = ["wechat:owner-private-room"]
    gate_path.write_text(yaml.safe_dump(gate_data, allow_unicode=True), encoding="utf-8")

    with closing(Store(tmp_path / "data")) as store:
        manager = ConfigManager(directory, store)
        raw_stored = store.db.execute(
            "SELECT data FROM config_versions WHERE version = ?", (manager.version,)
        ).fetchone()[0]
        assert "plain-console-secret-987654" not in raw_stored
        assert "plain-channel-secret-123456" not in raw_stored
        stored = json.loads(raw_stored)
        assert stored["runtime"]["console_token"] == REDACTED_PLACEHOLDER
        assert stored["channels"]["channels"][0]["token"] == REDACTED_PLACEHOLDER
        # In-memory snapshot retains live credentials.
        assert manager.current.runtime.console_token == "plain-console-secret-987654"
        assert manager.current.channels.channels[0].token == "plain-channel-secret-123456"
        # store/timeline.py _owner_destinations still reads required fields.
        places, _ = store._owner_destinations()
        assert "console:owner" in places
        assert "wechat:owner-private-room" in places

        # Restart against unredacted legacy row matching current config keeps version stable.
        unredacted = manager.current.model_dump(mode="json")
        store.db.execute("INSERT INTO config_versions VALUES (?, ?)", (140, json.dumps(unredacted)))
        restarted = ConfigManager(directory, store)
        assert restarted.version == 140
        restarted_again = ConfigManager(directory, store)
        assert restarted_again.version == 140


def test_in_process_console_token_rotation_still_bumps_version(tmp_path):
    directory = tmp_path / "config"
    shutil.copytree("config", directory)
    with closing(Store(tmp_path / "data")) as store:
        manager = ConfigManager(directory, store)
        assert manager.version == 1
        runtime_path = directory / "runtime.yaml"
        runtime_data = yaml.safe_load(runtime_path.read_text(encoding="utf-8"))
        runtime_data["console_token"] = "rotated-console-secret-555555"
        runtime_path.write_text(yaml.safe_dump(runtime_data, allow_unicode=True), encoding="utf-8")
        assert manager.reload() is True
        assert manager.version == 2
        assert manager.current.runtime.console_token == "rotated-console-secret-555555"
        raw_stored = store.db.execute("SELECT data FROM config_versions WHERE version = 2").fetchone()[0]
        assert "rotated-console-secret-555555" not in raw_stored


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
