from unittest.mock import AsyncMock

import pytest

from hypo_agent.capability import Capabilities
from hypo_agent.capability.backend import pin_backend, pinned_backend
from hypo_agent.schema import CapCall, Label, Transport, new_id
from hypo_agent.schema.base import READONLY_PRIVATE


def new_call(active_delivery, status='received'):
    node, delivery = active_delivery
    return CapCall(id=new_id('cap'), trace_id=delivery.trace_id, dlv_id=delivery.id, from_node=node.id,
        capability_id='booking.lessons.list', args={}, status=status)


def real_transport(path='/tmp/synthetic-original.sock'):
    return Transport(type='http', endpoint='http://adapter.example.test', unix_socket=path)


@pytest.mark.parametrize('change', ['legacy-fixture-to-real', 'pinned-fixture-to-real', 'different-socket'])
async def test_startup_does_not_query_or_execute_on_changed_backend(ctx, active_delivery, change):
    call = new_call(active_delivery, 'running')
    cap = ctx.capability.capability(call.capability_id)
    if change == 'different-socket':
        cap.transport = real_transport()
    if change != 'legacy-fixture-to-real':
        pin_backend(ctx, call, cap)
    ctx.store.cap_calls.put(call)
    cap.transport = real_transport('/tmp/synthetic-replacement.sock')
    restarted = Capabilities(ctx)
    restarted.transports['http'].query = AsyncMock()
    restarted.transports['http'].call = AsyncMock()
    await restarted.start()
    restored = ctx.store.cap_calls.require(call.id)
    assert restored.status == 'failed' and '后端' in restored.last_error.message
    entry = ctx.store.journal.list(trace_id=call.trace_id)[-1]
    assert entry.outcome == 'failed' and '后端' in entry.summary
    restarted.transports['http'].query.assert_not_awaited()
    restarted.transports['http'].call.assert_not_awaited()


async def test_configured_backend_label_survives_call_and_recovery(ctx, active_delivery, monkeypatch):
    call = new_call(active_delivery)
    original = ctx.capability.capability(call.capability_id)
    original.transport = real_transport()
    original.labels = [Label(info_class=READONLY_PRIVATE)]
    run = AsyncMock(return_value={'lessons': []})
    monkeypatch.setattr(ctx.capability.transports['http'], 'call', run)
    result = await ctx.capability.call(call)
    label = Label(info_class=READONLY_PRIVATE, node_id=call.from_node)
    assert result.status == 'ok' and label in result.labels
    assert pinned_backend(ctx, call)
    run.assert_awaited_once()

    interrupted = new_call(active_delivery, 'unknown')
    pin_backend(ctx, interrupted, original)
    ctx.store.cap_calls.put(interrupted)
    query = AsyncMock(return_value={'state': 'ok', 'result': {'lessons': []}})
    monkeypatch.setattr(ctx.capability.transports['http'], 'query', query)
    restored = await ctx.capability.query(interrupted.id)
    assert restored.status == 'ok' and label in ctx.store.cap_calls.require(interrupted.id).labels
    query.assert_awaited_once()
    run.assert_awaited_once()
