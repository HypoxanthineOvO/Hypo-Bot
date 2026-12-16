from unittest.mock import AsyncMock
import httpx
import pytest
from hypo_agent.schema import PlaceTarget, SendContent, SendRequest, new_id


@pytest.fixture
def make_send(ctx, monkeypatch):
    ctx.config.current.runtime.retry_interval_s = 0
    notify = AsyncMock()
    monkeypatch.setattr(ctx.gate, "notify_owner", notify, raising=False)
    def make(target=None, **kwargs):
        return SendRequest(id=new_id("snd"), trace_id="system", from_node="core",
            kind=kwargs.pop("kind", "say"), target=target or PlaceTarget(place="sim_qq:project-group"),
            content=kwargs.pop("content", [SendContent(type="text", text="测试消息")]),
            content_hash="test", status=kwargs.pop("status", "approved"), **kwargs)
    return make


@pytest.fixture
async def adapter(ctx):
    await ctx.http.aclose()
    def install(handler):
        ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return install


def caps():
    return httpx.Response(200, json={"can_send": True})
