from unittest.mock import AsyncMock
import httpx
import pytest
from hypo_agent.capability import Capabilities
from hypo_agent.capability.transports import HttpTransport
from hypo_agent.schema import CapCall, new_id


def running_call(active_delivery):
    node, delivery = active_delivery
    return CapCall(id=new_id("cap"), trace_id=delivery.trace_id, dlv_id=delivery.id,
        from_node=node.id, capability_id="booking.lessons.create", args={"at": "周三"}, status="running")


@pytest.mark.asyncio
async def test_restart_finds_prior_effect_without_repeating(ctx, active_delivery):
    call = running_call(active_delivery)
    cap = ctx.capability.capability(call.capability_id)
    effect = await ctx.capability.transport.call(cap, call.id, call.args)
    ctx.store.cap_calls.put(call)
    restarted = Capabilities(ctx)
    restarted.transport.call = AsyncMock(side_effect=AssertionError("不应重复执行"))
    await restarted.start()
    recovered = await restarted.query(call.id)
    assert recovered.status == "ok" and recovered.result == effect
    restarted.transport.call.assert_not_called()
    assert len(restarted.transport.results) == 0


@pytest.mark.asyncio
async def test_restart_queries_before_retrying_absent(ctx, active_delivery):
    call = running_call(active_delivery)
    ctx.store.cap_calls.put(call)
    restarted = Capabilities(ctx)
    original_query, original_call = restarted.transport.query, restarted.transport.call
    order = []

    async def query(cap_id):
        order.append("query")
        assert ctx.store.cap_calls.require(cap_id).status == "unknown"
        return await original_query(cap_id)

    async def execute(*args):
        order.append("execute")
        return await original_call(*args)

    restarted.transport.query, restarted.transport.call = query, execute
    await restarted.start()
    assert order == ["query", "execute"]
    assert ctx.store.cap_calls.require(call.id).status == "ok"


@pytest.mark.asyncio
async def test_unknown_without_status_query_notifies_and_never_retries(ctx, active_delivery, monkeypatch):
    call = running_call(active_delivery)
    ctx.capability.capability(call.capability_id).supports_status_query = False
    ctx.store.cap_calls.put(call)
    notify = AsyncMock()
    monkeypatch.setattr(ctx.gate, "notify_owner", notify, raising=False)
    restarted = Capabilities(ctx)
    restarted.transport.call, restarted.transport.query = AsyncMock(), AsyncMock()
    await restarted.start()
    assert (await restarted.query(call.id)).status == "unknown"
    assert (await restarted.call(call)).status == "unknown"
    restarted.transport.call.assert_not_called()
    restarted.transport.query.assert_not_called()
    notify.assert_awaited_once()
    event = ctx.store.events.list(dedup_key="cap_unknown:" + call.id)[0]
    assert event.payload["to"] == "director"
    assert event.payload["type"] == "capability_unknown"
    assert event.payload["source_dlv_id"] == call.dlv_id


async def test_attention_reuses_legacy_recovery_event_when_notification_needs_retry(ctx, active_delivery, monkeypatch):
    call = running_call(active_delivery)
    notify = AsyncMock()
    monkeypatch.setattr(ctx.gate, "notify_owner", notify, raising=False)
    event = await ctx.inbox.internal("system", "cap_unknown:" + call.id, {
        "to": "director", "type": "capability_unknown", "cap_id": call.id,
        "capability_id": call.capability_id,
        "message": "能力结果不明，请核实，不要换编号自动重做。",
    })
    await ctx.capability.attention(call)
    notify.assert_awaited_once()
    assert ctx.store.events.list(dedup_key=event.dedup_key) == [event]


@pytest.mark.parametrize(("error", "status", "code"), [
    ("alarm_id_conflict", "failed", "invalid_request"),
    ("running", "unknown", "unavailable"),
    ("unknown", "unknown", "unavailable"),
])
async def test_http_call_conflict_reaches_lifecycle_with_correct_status(ctx, active_delivery, monkeypatch,
                                                               error, status, code):
    call = running_call(active_delivery)
    cap = ctx.capability.capability(call.capability_id)
    cap.transport.type, cap.transport.endpoint = "http", "http://bridge.test"
    cap.supports_status_query = True
    notify = AsyncMock()
    monkeypatch.setattr(ctx.gate, "notify_owner", notify, raising=False)
    requests = []

    def bridge(request):
        requests.append(request.method)
        if request.method == "POST":
            return httpx.Response(409, json={"error": error})
        return httpx.Response(200, json={"state": "running"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(bridge)) as http:
        monkeypatch.setitem(ctx.capability.transports, "http", HttpTransport(http))
        result = await ctx.capability.execute(call, cap)
        assert (result.status, result.last_error.code) == (status, code)
        assert ctx.store.cap_calls.require(call.id) == result
        assert (await ctx.capability.query(call.id)).status == status
    assert requests == (["POST", "GET"] if status == "unknown" else ["POST"])
    assert notify.await_count == (1 if status == "unknown" else 0)
