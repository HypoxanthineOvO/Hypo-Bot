import json
from unittest.mock import Mock
import httpx
import pytest
from hypo_agent.schema import OwnerTarget


@pytest.mark.asyncio
@pytest.mark.parametrize("supports", [True, False])
async def test_unknown_recovery_reuses_original_topic_not_current_config(ctx, make_send, adapter, monkeypatch, supports):
    request = make_send(target=OwnerTarget(owner_tier="info", topic="项目进展"))
    ctx.config.current.runtime.retries = 2
    resolver = Mock(return_value="original-topic")
    monkeypatch.setattr(ctx.gate, "resolve_topic", resolver, raising=False)
    monkeypatch.setattr(ctx.gate, "resolve_target", lambda r: ["sim_qq:owner-direct"])
    payloads = []
    recovering = False
    def handle(req):
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"supports_topics": True if recovering else supports})
        if req.method == "POST":
            payloads.append(json.loads(req.content))
            if not recovering:
                raise httpx.ReadTimeout("回执丢失")
            if len(payloads) == 2:
                raise httpx.ConnectError("重放首次未连通")
            return httpx.Response(200, json={"channel_message_id": "one"})
        if not recovering:
            raise httpx.ReadTimeout("暂时查不到")
        return httpx.Response(200, json={"state": "not_seen"})
    adapter(handle)
    assert (await ctx.outbound.send(request)).status == "unknown"
    resolver.assert_called_once()
    resolver.reset_mock(side_effect=True)
    resolver.side_effect = AssertionError("恢复时不能重新解析话题")
    recovering = True
    await ctx.outbound.reconcile()
    assert ctx.store.sends.require(request.id).status == "sent"
    assert len(payloads) == 3 and payloads[0] == payloads[1] == payloads[2]
    assert payloads[1].get("topic") == ("original-topic" if supports else None)
    resolver.assert_not_called()
