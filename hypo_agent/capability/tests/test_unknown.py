from unittest.mock import AsyncMock
import httpx
import pytest
from hypo_agent.capability import Capabilities
from hypo_agent.capability.backend import pin_backend
from hypo_agent.schema import CapCall, new_id


def make_running(active_delivery):
    node, delivery = active_delivery
    return CapCall(id=new_id("cap"), trace_id=delivery.trace_id, dlv_id=delivery.id,
        from_node=node.id, capability_id="booking.lessons.create", args={}, status="running")


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [{"state": "running"}, {"state": "unknown"}, {},
                                    {"state": "ok", "result": "坏结果"}])
async def test_status_not_confirmed_never_retries(ctx, active_delivery, monkeypatch, answer):
    call = make_running(active_delivery)
    cap = ctx.capability.capability(call.capability_id)
    cap.transport.type, cap.transport.endpoint = "http", "http://unused.invalid"
    pin_backend(ctx, call, cap)
    ctx.store.cap_calls.put(call)
    monkeypatch.setattr(ctx.gate, "notify_owner", AsyncMock(), raising=False)
    restarted = Capabilities(ctx)
    restarted.transports["http"].query = AsyncMock(return_value=answer)
    restarted.transports["http"].call = AsyncMock()
    await restarted.start()
    assert ctx.store.cap_calls.require(call.id).status == "unknown"
    restarted.transports["http"].call.assert_not_called()
    ctx.gate.notify_owner.assert_awaited_once()


@pytest.mark.asyncio
async def test_transport_timeout_keeps_write_unknown(ctx, active_delivery, monkeypatch):
    call = make_running(active_delivery)
    call.status = "received"
    monkeypatch.setattr(ctx.gate, "notify_owner", AsyncMock(), raising=False)
    execute = AsyncMock(side_effect=httpx.ReadTimeout("模拟超时"))
    monkeypatch.setattr(ctx.capability.transport, "call", execute)
    result = await ctx.capability.call(call)
    assert result.status == "unknown"
    assert (await ctx.capability.call(call)).status == "unknown"
    execute.assert_awaited_once()
    ctx.gate.notify_owner.assert_awaited_once()


@pytest.mark.asyncio
async def test_confirmed_failure_does_not_retry(ctx, active_delivery):
    call = make_running(active_delivery)
    cap = ctx.capability.capability(call.capability_id)
    cap.transport.type, cap.transport.endpoint = "http", "http://unused.invalid"
    pin_backend(ctx, call, cap)
    ctx.store.cap_calls.put(call)
    restarted = Capabilities(ctx)
    restarted.transports["http"].query = AsyncMock(return_value={"state": "failed"})
    restarted.transports["http"].call = AsyncMock()
    await restarted.start()
    assert ctx.store.cap_calls.require(call.id).status == "failed"
    restarted.transports["http"].query.assert_awaited_once()
    restarted.transports["http"].call.assert_not_called()
