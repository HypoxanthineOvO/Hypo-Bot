from datetime import timedelta
from unittest.mock import AsyncMock
import pytest
from hypo_agent.console.health import overview
from hypo_agent.schema import AgentError, Delivery, Error, new_id


@pytest.mark.asyncio
async def test_missing_and_asleep_sessions_are_not_backend_errors(ctx):
    nodes = [node for node in ctx.store.nodes.list() if node.state != 'archived']
    states = {}
    for index, node in enumerate(nodes):
        node.session_ref = f'test-session-{index}'
        states[node.session_ref] = 'idle' if index == 0 else 'asleep' if index == 1 else 'missing'
        ctx.store.nodes.put(node)
    ctx.runtime.status = AsyncMock(side_effect=lambda ref: states[ref])
    ctx.runtime.ensure = AsyncMock()
    result = (await overview(ctx)).runtime
    assert result.ok is True
    assert result.detail == f'{len(nodes)} 个节点里 1 个会话在用，{len(nodes) - 1} 个用到时再建'
    ctx.runtime.ensure.assert_not_called()
    assert ctx.store.nodes.require(nodes[0].id).session_ref == nodes[0].session_ref


@pytest.mark.asyncio
async def test_without_sessions_probes_status_without_creating_any(ctx):
    ctx.runtime.status = AsyncMock(return_value='missing')
    ctx.runtime.ensure = AsyncMock()
    result = (await overview(ctx)).runtime
    assert result.ok is True
    ctx.runtime.status.assert_awaited_once_with('console-health-probe')
    ctx.runtime.ensure.assert_not_called()
    ctx.runtime.status = AsyncMock(side_effect=AgentError('unavailable', '测试底座断开'))
    assert (await overview(ctx)).runtime.ok is False


@pytest.mark.asyncio
async def test_delivery_backend_failure_and_later_success(ctx):
    node = ctx.nodes.director()
    delivery = Delivery(id=new_id('dlv'), trace_id='system', node_id=node.id, events=[], expect='note',
        status='failed', finished_at=ctx.now(), last_error=Error(code='forbidden', message='业务拒绝'))
    ctx.store.deliveries.put(delivery)
    assert (await overview(ctx)).runtime.ok is True
    delivery.last_error = Error(code='timeout', message='派送超过时限')
    ctx.store.deliveries.put(delivery)
    result = (await overview(ctx)).runtime
    assert result.ok is False and '1 个节点最近派送因底座失败' in result.detail
    recovered = delivery.model_copy(update={'id': new_id('dlv'), 'status': 'finished', 'last_error': None,
                                            'finished_at': ctx.now() + timedelta(seconds=1)})
    ctx.store.deliveries.put(recovered)
    assert (await overview(ctx)).runtime.ok is True


@pytest.mark.asyncio
async def test_missing_session_not_found_is_a_normal_response(ctx):
    node = ctx.nodes.director()
    node.session_ref = 'stale-session'
    ctx.store.nodes.put(node)
    ctx.runtime.status = AsyncMock(side_effect=AgentError('not_found', '会话不存在'))
    assert (await overview(ctx)).runtime.ok is True
