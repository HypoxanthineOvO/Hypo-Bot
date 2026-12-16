import asyncio
import shutil
import yaml
import pytest
from hypo_agent.config import ConfigManager
from .helpers import accept, mock_effects, pump


@pytest.mark.asyncio
async def test_running_threshold_reload_applies_to_next_batch(ctx, tmp_path):
    directory = tmp_path / "live-config"
    shutil.copytree(ctx.config.directory, directory)
    ctx.config = ConfigManager(directory, ctx.store)
    mock_effects(ctx)
    old = await accept(ctx)
    old_version = old.config_version
    watcher = asyncio.create_task(ctx.config.watch())
    try:
        await asyncio.sleep(.1)
        path = directory / "routing.yaml"
        data = yaml.safe_load(path.read_text())
        data["needs_action_threshold"] = .98
        path.write_text(yaml.safe_dump(data, allow_unicode=True))
        async def changed():
            while ctx.config.version == old_version:
                await asyncio.sleep(.02)
        await asyncio.wait_for(changed(), 3)
        assert ctx.config.version > old_version
        # 关闭在旧版的批次，不能因为处理前换版而使用新的门槛。
        assert (await pump(ctx, old)).tags.route.action == "direct"
        new = await pump(ctx, await accept(ctx))
        assert new.config_version == ctx.config.version
        assert new.tags.route.action == "record_only" and new.status == "done"
        for batch in (old, new):
            rows = [j for j in ctx.store.journal.list(trace_id=batch.id)
                    if j.module in ("A2", "B1", "B2", "B3", "B4")]
            assert rows and all(j.config_version == batch.config_version for j in rows)
            route = next(j for j in rows if j.module == "B4" and j.action == "route")
            check = next(c for c in route.detail["checks"] if c["name"] == "需要处理")
            assert check["value"] == .95
            assert check["threshold"] == (.7 if batch.id == old.id else .98)
            assert check["met"] == (batch.id == old.id)
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
