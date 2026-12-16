import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from hypo_agent.core import create_app
from hypo_agent.core.assembly import duty_loop


def test_owner_private_place_requires_assistant_channel(ctx):
    assert ctx.is_owner_place("console:owner")
    assert ctx.is_owner_place("sim_wechat:owner-direct")
    assert not ctx.is_owner_place("sim_wechat_owner:teacher-direct")
    assert not ctx.is_owner_place("sim_qq:project-group")


async def test_assembly_uses_direct_client_for_loopback_and_proxy_client_outside(tmp_path, demo_config):
    ctx = create_app(demo_config, tmp_path / "data").state.ctx
    try:
        for url in ("http://127.0.0.1:18423", "http://127.0.0.2", "http://localhost.:18423", "http://[::1]:18423"):
            assert ctx.http_for(url) is ctx.loopback_http
            assert ctx.http_for(url).trust_env is False
        assert ctx.http_for("https://example.test") is ctx.http and ctx.http.trust_env is True
    finally:
        await ctx.close_http()
        ctx.store.close()


async def test_duty_loop_logs_exception_and_continues():
    stopping = SimpleNamespace(is_set=Mock(side_effect=[False, False, True]),
                               wait=AsyncMock(side_effect=TimeoutError))
    duty = SimpleNamespace(run_once=AsyncMock(side_effect=[RuntimeError("temporary"), None]))
    ctx = SimpleNamespace(stopping=stopping, duty=duty, log=Mock())
    await duty_loop(ctx)
    assert duty.run_once.await_count == 2
    assert ctx.log.call_args.kwargs["detail"] == {"type": "RuntimeError"}


async def test_duty_loop_propagates_cancellation():
    ctx = SimpleNamespace(stopping=asyncio.Event(), log=Mock(),
                          duty=SimpleNamespace(run_once=AsyncMock(side_effect=asyncio.CancelledError)))
    with pytest.raises(asyncio.CancelledError):
        await duty_loop(ctx)
    ctx.log.assert_not_called()


@pytest.mark.asyncio
async def test_http_errors_and_debug_registration(tmp_path, adapter_mock, demo_config):
    import yaml
    config = demo_config
    path = config / "runtime.yaml"
    data = yaml.safe_load(path.read_text())
    data["test_hooks"] = True
    path.write_text(yaml.safe_dump(data))
    app = create_app(config, tmp_path / "data")
    await app.state.ctx.http.aclose()
    app.state.ctx.http = adapter_mock.client()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://core") as client:
            missing = await client.get("/not-found")
            assert missing.status_code == 404 and missing.json()["code"] == "not_found"
            assert (await client.post("/v1/debug/tick")).status_code == 401
            pending_effects = "/v1/debug/traces/sample-trace/pending-effects"
            assert (await client.get(pending_effects)).status_code == 401
            client.headers["Authorization"] = "Bearer demo-console"
            invalid = await client.post("/v1/debug/clock", json={"advance_s": "invalid"})
            assert invalid.status_code == 400 and invalid.json()["code"] == "invalid_request"
            assert (await client.post("/v1/debug/clock", json={"advance_s": 10})).status_code == 200
            assert app.state.ctx.clock_offset_s == 10
            assert (await client.get(pending_effects)).json() == {"pending": False}
            assert "/v1/debug/traces/{trace_id}/pending-effects" not in app.openapi()["paths"]
            app.state.ctx.config.current.runtime.test_hooks = False
            assert (await client.get(pending_effects)).status_code == 404
