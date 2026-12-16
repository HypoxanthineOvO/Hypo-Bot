import httpx
import pytest
from hypo_agent.schema import GateVerdict

# 旧版实际落盘的裁决文案，不和实现共享常量。
OLD_REASON = "直接放行发送（已关闭发前请示）"


@pytest.mark.parametrize("status,reason,confirmed,expected,operations", [
    ("approved", OLD_REASON, False, "blocked", []),
    ("sending", OLD_REASON + "；含早先读过的受限信息", False, "blocked", ["status"]),
    ("unknown", OLD_REASON, False, "blocked", ["status"]),
    ("unknown", OLD_REASON, True, "sent", ["status"]),
])
async def test_legacy_unchecked_is_never_resent(ctx, make_send, adapter, status, reason, confirmed, expected, operations):
    request = make_send(status=status, verdict=GateVerdict(decision="allow", reason=reason))
    ctx.store.sends.put(request)
    ctx.store.set_send_route(request.id, request.target.place)
    calls = []

    def handle(req):
        assert req.method == "GET" and req.url.path.endswith(f"/v1/send/{request.id}")
        calls.append("status")
        body = {"state": "sent", "channel_message_id": "remote"} if confirmed else {"state": "not_seen"}
        return httpx.Response(200, json=body)

    adapter(handle)
    await ctx.outbound.reconcile()
    assert calls == operations
    stored = ctx.store.sends.require(request.id)
    assert stored.status == expected
    if expected == "blocked":
        assert stored.verdict.decision == "block"
    ctx.gate.notify_owner.assert_not_called()


@pytest.mark.parametrize("reason,decided_by", [("本人同意这次发送", "owner"), ("逐类检查通过", "rules")])
async def test_reconcile_keeps_valid_approvals(ctx, make_send, adapter, reason, decided_by):
    request = make_send(verdict=GateVerdict(decision="allow", reason=reason, decided_by=decided_by))
    ctx.store.sends.put(request)
    calls = []

    def handle(req):
        calls.append(req.method)
        if req.method == "GET":
            return httpx.Response(200, json={"can_send": True})
        return httpx.Response(200, json={"channel_message_id": "remote"})

    adapter(handle)
    await ctx.outbound.reconcile()
    assert calls == ["GET", "POST"]
    assert ctx.store.sends.require(request.id).status == "sent"
