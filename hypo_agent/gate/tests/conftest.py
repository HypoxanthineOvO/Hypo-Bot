"""出口测试只替换发送效果，不接触真实渠道。"""
import pytest


@pytest.fixture
async def sent(ctx):
    async def send(request):
        request.status = "sent"
        ctx.store.sends.put(request)
        return request
    ctx.outbound.send = send
    return ctx
