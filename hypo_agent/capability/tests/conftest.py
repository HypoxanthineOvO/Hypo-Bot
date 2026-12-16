"""只替换本包单测的出口；不在业务实现中兼容 W0 的放行桩。"""
import pytest


@pytest.fixture(autouse=True)
def capability_gate(ctx, monkeypatch):
    async def allow(call, capability):
        call.status = "running"
        return call
    monkeypatch.setattr(ctx.gate, "check_capability", allow)
