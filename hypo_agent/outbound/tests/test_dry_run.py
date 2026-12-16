import httpx
import pytest
from hypo_agent.schema import OwnerTarget


@pytest.mark.asyncio
async def test_owner_fallback_dry_run_is_checked_before_adapter_call(ctx, make_send, adapter, monkeypatch):
    request = make_send(target=OwnerTarget(owner_tier="info"))
    monkeypatch.setattr(ctx.gate, "resolve_target", lambda r: [
        "sim_qq:owner-direct", "sim_tg:owner-direct", "sim_wechat:owner-direct"], raising=False)
    ctx.config.current.gate.dry_run_channels = ["sim_tg"]
    operations = []
    def handle(req):
        operations.append((req.method, req.url.path))
        assert "/sim_qq/" in req.url.path
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send": True})
        return httpx.Response(403, json={"code": "forbidden", "message": "拒绝发送"})
    adapter(handle)
    result = await ctx.outbound.send(request)
    assert result.status == "dry_run" and result.attempts == 1
    assert len(operations) == 2
    entries = [j for j in ctx.store.journal.list() if j.module == "E5"]
    assert len(entries) == 1 and entries[0].summary == "演习模式，只记录不发送"
    ctx.gate.notify_owner.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("setting,value", [("dry_run", True), ("dry_run_places", ["sim_qq:project-group"])])
async def test_direct_dry_run_never_calls_adapter(ctx, make_send, adapter, setting, value):
    setattr(ctx.config.current.gate, setting, value)
    adapter(lambda req: pytest.fail("演习模式不能调用适配器"))
    result = await ctx.outbound.send(make_send())
    assert result.status == "dry_run" and result.attempts == 0


@pytest.mark.asyncio
async def test_dry_run_config_changed_during_preflight_is_honored(ctx, make_send, adapter):
    def handle(req):
        assert req.method == "GET"
        ctx.config.current.gate.dry_run = True
        return httpx.Response(200, json={"can_send": True})
    adapter(handle)
    result = await ctx.outbound.send(make_send())
    assert result.status == "dry_run"
