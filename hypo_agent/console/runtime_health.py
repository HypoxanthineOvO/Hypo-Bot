"""底座可用性和节点会话是否已建立分开判断。"""
import asyncio
from datetime import datetime
from hypo_agent.schema import AgentError, ComponentHealth
from .readonly import read_console


def failed_runtime_nodes(ctx, node_ids):
    if not node_ids:
        return 0
    latest = {}
    rows = ctx.store.db.execute(
        "SELECT json_extract(data,'$.node_id'), json_extract(data,'$.status'), "
        "json_extract(data,'$.finished_at'), json_extract(data,'$.submitted_at'), "
        "json_extract(data,'$.last_error.code') "
        "FROM deliveries WHERE json_extract(data,'$.status') IN ('finished','failed') ORDER BY rowid"
    )
    for sequence, (node_id, status, finished_at, submitted_at, error_code) in enumerate(rows):
        if node_id not in node_ids:
            continue
        at_raw = finished_at or submitted_at
        key = (datetime.fromisoformat(at_raw).timestamp() if at_raw else float('-inf'), sequence)
        previous = latest.get(node_id)
        if previous is None or key > previous[0]:
            latest[node_id] = (key, status, error_code)
    return sum(status == 'failed' and error_code in {'unavailable', 'timeout', 'internal'}
               for _, status, error_code in latest.values())


async def runtime_health(ctx):
    nodes = await read_console(ctx, lambda view: [node for node in view.store.nodes.list(limit=None)
                                                 if node.state != 'archived'])
    if ctx.runtime is None:
        return ComponentHealth(id='runtime', name='会话底座', ok=False, detail='会话底座暂时不可用')
    active, deferred, errors = 0, 0, 0
    backend = getattr(ctx.runtime, "backend", None)
    probe_backend = getattr(backend, "probe", None)
    probed = [node.session_ref for node in nodes if node.session_ref]
    deferred += len(nodes) - len(probed)

    async def probe(ref):
        try:
            status = (await backend.status(ref, health=True) if probe_backend else
                      await asyncio.wait_for(ctx.runtime.status(ref), timeout=.5))
            if status in {'unavailable', 'error'} or not isinstance(status, str):
                return 'error'
            return 'deferred' if status in {'missing', 'asleep'} else 'active'
        except AgentError as exc:
            return 'deferred' if exc.error.code == 'not_found' else 'error'
        except Exception:
            return 'error'

    if probe_backend:
        try:
            errors += not await probe_backend()
        except Exception:
            errors += 1
    if probed:
        for outcome in await asyncio.gather(*(probe(ref) for ref in probed)):
            if outcome == 'active':
                active += 1
            elif outcome == 'deferred':
                deferred += 1
            else:
                errors += 1
    elif not probe_backend:
        # 没有会话时也只读探测，不调用 ensure 创建会话。
        try:
            status = await asyncio.wait_for(ctx.runtime.status('console-health-probe'), timeout=.5)
            if status in {'unavailable', 'error'} or not isinstance(status, str):
                errors += 1
        except AgentError as exc:
            errors += exc.error.code != 'not_found'
        except Exception:
            errors += 1
    failed = await read_console(ctx, failed_runtime_nodes, {node.id for node in nodes})
    detail = f'{len(nodes)} 个节点里 {active} 个会话在用，{deferred} 个用到时再建'
    if errors:
        detail += f'；底座暂时不可用，{errors} 次状态查询未完成'
    if failed:
        detail += f'；{failed} 个节点最近派送因底座失败'
    return ComponentHealth(id='runtime', name='Pi 会话底座' if getattr(backend, 'name', None) == 'pi' else '会话底座', ok=not errors and not failed,
                           detail=detail)
