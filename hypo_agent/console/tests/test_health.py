import asyncio
from pathlib import Path
from datetime import timedelta
import httpx
import pytest
import yaml
from hypo_agent.console import health
from hypo_agent.console.architecture import architecture_response
from hypo_agent.console.health import NAMES, overview, judge_health


@pytest.mark.asyncio
async def test_configuration_validation_failure_visible(ctx, monkeypatch):
    def invalid():
        raise ValueError('routing.yaml 的 direct_threshold 必须不超过 1')
    monkeypatch.setattr(ctx.config, 'load', invalid)
    version = ctx.config.version
    assert ctx.config.reload() is False
    result = await overview(ctx)
    assert result.config_version == version
    entry = result.system_journal[-1]
    assert entry.outcome == 'failed' and entry.module == 'core'
    assert '配置校验失败' in entry.summary
    assert 'routing.yaml' in entry.detail['error']


@pytest.mark.asyncio
async def test_recent_module_counts_and_runtime_failure(ctx):
    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(503, json={'ok': True})))
    old = ctx.entry('system', 'A1', 'error', '昨天的失败', outcome='failed')
    old.at -= timedelta(days=2)
    ctx.store.journal.put(old)
    ctx.log('system', 'A1', 'error', '今天的失败', outcome='failed')
    ctx.log('system', 'A1', 'accept', '已经恢复')
    node = ctx.nodes.director()
    node.session_ref = '测试会话'
    ctx.store.nodes.put(node)
    async def unavailable(ref):
        raise RuntimeError('不要泄漏内部异常')
    ctx.runtime.status = unavailable
    result = await overview(ctx)
    module = next(m for m in result.modules if m.id == 'A1')
    assert (module.processed, module.failures, module.ok) == (2, 1, True)
    assert all(not adapter.ok for adapter in result.adapters)
    assert result.runtime.ok is False
    assert '不要泄漏' not in result.runtime.detail
    ctx.judge.set_available(False)
    assert judge_health(ctx).ok is False
    assert (await overview(ctx)).judge.ok is False


def test_module_names_match_architecture():
    path = Path(__file__).resolve().parents[3] / 'architecture' / 'modules.yaml'
    architecture = yaml.safe_load(path.read_text())
    expected = {row['id']: row['名称'] for row in architecture['模块']}
    assert {key: value for key, value in NAMES.items() if key != 'core'} == expected


async def test_overview_and_architecture_share_module_scan_with_concurrent_probes(ctx, monkeypatch):
    module_started = asyncio.Event()
    adapter_started = asyncio.Event()
    runtime_started = asyncio.Event()
    release = asyncio.Event()
    scans = 0
    read_console = health.read_console
    runtime_health = health.runtime_health
    probe_adapter = health._adapter_health

    async def read(ctx, query, *args):
        nonlocal scans
        if query is health._overview_data:
            scans += 1
            module_started.set()
            await release.wait()
        return await read_console(ctx, query, *args)

    async def runtime(ctx):
        runtime_started.set()
        await release.wait()
        return await runtime_health(ctx)

    async def adapter(ctx, channel):
        adapter_started.set()
        await release.wait()
        return await probe_adapter(ctx, channel)

    monkeypatch.setattr(health, 'read_console', read)
    monkeypatch.setattr(health, 'runtime_health', runtime)
    monkeypatch.setattr(health, '_adapter_health', adapter)
    requests = [asyncio.create_task(load(ctx)) for load in (overview, architecture_response, overview)]
    try:
        await asyncio.wait_for(asyncio.gather(module_started.wait(), adapter_started.wait(),
                                              runtime_started.wait()), 2)
        assert scans == 1
    finally:
        release.set()
        await asyncio.gather(*requests)
    assert scans == 1
    assert requests[0].result() is requests[2].result()
