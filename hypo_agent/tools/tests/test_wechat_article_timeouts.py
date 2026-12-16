import httpx
import pytest

from adapters.wechat.source import HypoWechatSource, SourceError
from hypo_agent.schema import AgentError
from hypo_agent.tools.contact_requests import adapter_call, wechat_channel
from .test_contact_requests import wechat


@pytest.mark.parametrize("resource", ["messages/up-21/article?account=wechat", "moments/21/article"])
async def test_article_read_timeout(ctx, wechat, resource):
    adapter, _ = wechat
    budgets = []

    async def record(request):
        budgets.append(request.extensions["timeout"]["read"])

    async def slow_upstream(request):
        await record(request)
        raise httpx.ReadTimeout("slow")

    ctx.http.event_hooks["request"].append(record)
    adapter.source.http.event_hooks["request"].append(slow_upstream)
    with pytest.raises(AgentError) as failure:
        await adapter_call(ctx, wechat_channel(ctx, "wechat"), "GET", "/v1/wechat/" + resource)
    assert budgets == [55.0, 45.0]
    assert failure.value.error.code == "unavailable"
    assert failure.value.error.retryable
    assert str(failure.value) == "微信查询超时"


async def test_source_distinguishes_timeout_and_connect_error():
    def upstream(request):
        if request.url.path.endswith("/article"):
            assert request.extensions["timeout"]["read"] == 45.0
            raise httpx.ReadTimeout("slow")
        assert request.extensions["timeout"]["read"] == 10.0
        raise httpx.ConnectError("offline")

    source = HypoWechatSource("http://upstream", None, transport=httpx.MockTransport(upstream))
    async with source.http:
        with pytest.raises(SourceError, match="Hypo-WeChat 请求超时：ReadTimeout") as slow:
            await source.article("wechat", "21")
        assert slow.value.code == "timeout"
        with pytest.raises(SourceError) as offline:
            await source.accounts()
        assert offline.value.code == "unreachable"
