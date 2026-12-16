import asyncio
from datetime import datetime, timedelta, timezone
import time
from types import SimpleNamespace
from hypo_agent.schema import *
from .presentation import Presentation, ordered
from .names import channel_name
from .runtime_health import runtime_health
from .module_health import judge_waiting, module_status
from .readonly import read_console

NAMES = {'A1': '收消息', 'A2': '语音转文字', 'A3': '信箱', 'A4': '发消息',
         'B1': '认人', 'B2': '辨事', 'B3': '归属', 'B4': '分流', 'B5': '节奏',
         'C1': '和你对话', 'C2': '接没人管的事', 'C3': '派活和协调', 'C4': '调整组织',
         'D1': '部门经理', 'D2': '员工', 'D3': '发言人', 'D4': '会话运行接口', 'D5': '底座',
         'E1': '权限检查', 'E2': '请示你', 'E3': '通知分档', 'E4': '发送记录', 'E5': '演习模式',
         'F1': '花名册', 'F2': '规章', 'F3': '组织架构图', 'F4': '档案', 'F5': '当前状态',
         'F6': '流水账', 'F7': '整理', 'G1': '定时器', 'G2': '任务台账', 'G3': '定时项',
         'H1': '控制台对话', 'H2': '日志页面', 'H3': '模拟渠道', 'X1': '业务系统', 'X2': '别的机器',
         SYSTEM_MODULE_ID: SYSTEM_MODULE_NAME}


def judge_health(ctx):
    available = getattr(ctx.judge, 'available', None)
    return ComponentHealth(id='judge', name='判断器', ok=available is True,
        detail='判断器可用' if available is True else
               '判断器暂时不可用' if available is False else '暂未取得判断器状态')


RECENT_MODULE_SQL = """SELECT id, json_extract(data,'$.at'), json_extract(data,'$.outcome')
    FROM journal WHERE json_extract(data,'$.module') = ? AND json_extract(data,'$.at') >= ?
    AND (julianday(json_extract(data,'$.at')) >= julianday(?) OR julianday(json_extract(data,'$.at')) IS NULL)"""


def _recent_module(ctx, module, cutoff, wall_floor, instant_floor):
    processed = failures = skipped = 0
    last_key, last_outcome = None, None
    db = ctx.store.db
    for entry_id, at, outcome in db.execute(RECENT_MODULE_SQL, (module, wall_floor, instant_floor)):
        stamp = datetime.fromisoformat(at)
        if stamp.timestamp() < cutoff:
            continue
        skipped += outcome == 'skipped'
        processed += outcome != 'skipped'
        failures += outcome == 'failed'
        key = stamp, entry_id
        if last_key is None or key > last_key:
            last_key, last_outcome = key, outcome
    if last_key is None:
        return processed, failures, skipped, []
    summary = action = code = None
    if last_outcome == 'failed' and module in {'B2', 'B3'}:
        summary, action, code = db.execute("""SELECT json_extract(data,'$.summary'),
            json_extract(data,'$.action'), json_extract(data,'$.detail.code') FROM journal WHERE id = ?""",
            (last_key[1],)).fetchone()
    last = SimpleNamespace(outcome=last_outcome, summary=summary or '', action=action or '',
                           detail={'code': code} if code is not None else {})
    return processed, failures, skipped, [last]


def module_health(ctx, names=None, journal=None):
    names = NAMES if names is None else names
    cutoff = ctx.now().timestamp() - 86400
    modules, waiting = [], judge_waiting(ctx)
    # ISO text sorts by wall time. Any legal offset is less than a day, so
    # use an indexable lower bound and compare exact instants inside that range.
    instant = datetime.fromtimestamp(cutoff, timezone.utc)
    wall_floor = (instant - timedelta(days=1)).replace(tzinfo=None).isoformat(timespec='seconds')
    # SQLite rounds to milliseconds and may reject unusually large offsets.
    # Keep a margin for rounded timestamps and check the exact cutoff in Python.
    instant_floor = (instant - timedelta(milliseconds=1)).isoformat()
    for id, name in names.items():
        if journal is not None:
            recent = [j for j in journal if j.module == id and j.at.timestamp() >= cutoff]
            failures = sum(j.outcome == 'failed' for j in recent)
            skipped = sum(j.outcome == 'skipped' for j in recent)
            processed = len(recent) - skipped
        else:
            processed, failures, skipped, recent = _recent_module(ctx, id, cutoff, wall_floor, instant_floor)
        ok, detail = module_status(ctx, id, recent, waiting)
        modules.append(ModuleHealth(id=id, name=name, processed=processed,
                                    failures=failures, skipped=skipped, ok=ok, detail=detail))
    return modules


def _overview_data(ctx):
    modules = module_health(ctx)
    sys_rows = ctx.store.db.execute(
        "SELECT data FROM journal WHERE json_extract(data,'$.trace_id')='system' ORDER BY rowid DESC LIMIT 30"
    ).fetchall()
    system_journal = ordered([JournalEntry.model_validate_json(row[0]) for row in reversed(sys_rows)])
    return modules, system_journal


async def _shared(ctx, name, load):
    cache = vars(ctx.store).setdefault('_console_health_cache', {})
    key = ctx.config.version, getattr(ctx.judge, 'available', None)
    cached = cache.get(name)
    if cached is not None and cached[0] == key:
        _, task, expires = cached
        if not task.done() or time.monotonic() < expires:
            return await asyncio.shield(task)

    async def refresh():
        try:
            result = await load()
        except BaseException:
            if cache.get(name, (None, None))[1] is asyncio.current_task():
                cache.pop(name, None)
            raise
        if cache.get(name, (None, None))[1] is asyncio.current_task():
            ttl = 0 if ctx.config.current.runtime.backend == "fake" else 2
            cache[name] = key, asyncio.current_task(), time.monotonic() + ttl
        return result

    task = asyncio.create_task(refresh())
    cache[name] = key, task, 0
    return await asyncio.shield(task)


async def shared_module_health(ctx):
    return await _shared(ctx, 'modules', lambda: read_console(ctx, _overview_data))


async def _adapter_health(ctx, channel):
    ok, detail = False, '渠道未启用'
    if channel.enabled:
        try:
            response = await ctx.http_for(channel.endpoint).get(channel.endpoint.rstrip('/') + '/v1/health', timeout=.5,
                headers={'Authorization': f'Bearer {channel.token}'})
            response.raise_for_status()
            status = Health.model_validate(response.json())
            ok, detail = status.ok, '连接正常' if status.ok else '适配器报告异常'
        except Exception:
            detail = '适配器暂时不可用'
    return ComponentHealth(id=channel.id, name=channel_name(channel), ok=ok, detail=detail)


async def _overview(ctx):
    version = ctx.config.version
    probes = [_adapter_health(ctx, channel) for channel in ctx.config.current.channels.channels]
    (modules, system_journal), runtime, *adapters = await asyncio.gather(
        shared_module_health(ctx), runtime_health(ctx), *probes)
    result = OverviewResponse(modules=modules, adapters=adapters,
        runtime=runtime, config_version=version, judge=judge_health(ctx), system_journal=system_journal)
    return await read_console(ctx, lambda view: Presentation(view).model(result))


async def overview(ctx):
    return await _shared(ctx, 'overview', lambda: _overview(ctx))
