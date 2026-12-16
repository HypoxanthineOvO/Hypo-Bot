"""流水账按落盘顺序续读，不能用随机 ULID 或业务时间推断提交顺序。"""
import asyncio
import time
from hypo_agent.schema import AgentError, JournalEntry
from .presentation import Presentation
from .readonly import read_console


def cursor_row(ctx, cursor):
    if not cursor:
        return 0
    if cursor == 'latest':
        row = ctx.store.db.execute('SELECT COALESCE(MAX(rowid), 0) FROM journal').fetchone()
        return max(0, row[0] - 1)
    row = ctx.store.db.execute('SELECT rowid FROM journal WHERE id=?', (cursor,)).fetchone()
    if row is None:
        raise AgentError('invalid_request', '续读位置不存在，请重新连接实时记录')
    return row[0]


def _stream_page(ctx, rowid):
    rows = ctx.store.db.execute(
        'SELECT rowid, data FROM journal WHERE rowid>? ORDER BY rowid LIMIT 100',
        (rowid,)).fetchall()
    if not rows:
        return []
    view = Presentation(ctx)
    page = []
    for sequence, data in rows:
        entry = view.model(JournalEntry.model_validate_json(data))
        page.append((sequence, f'id: {entry.id}\nevent: journal\ndata: {entry.model_dump_json()}\n\n'))
    return page


def open_stream_page(ctx, cursor):
    rowid = cursor_row(ctx, cursor)
    return rowid, _stream_page(ctx, rowid)


async def journal_stream(ctx, request, rowid, page=None):
    yield ': connected\n\n'
    heartbeat = time.monotonic()
    while (not ctx.shutdown_requested.is_set() and not ctx.stopping.is_set()
           and not await request.is_disconnected()):
        if page is None:
            page = await read_console(ctx, _stream_page, rowid)
        if page:
            for index, (sequence, data) in enumerate(page):
                if ctx.shutdown_requested.is_set() or ctx.stopping.is_set() or await request.is_disconnected():
                    return
                yield data
                rowid = sequence
                if (index + 1) % 10 == 0:
                    await asyncio.sleep(0)
            heartbeat = time.monotonic()
            page = None
            continue
        elif time.monotonic() - heartbeat >= 15:
            yield ': heartbeat\n\n'
            heartbeat = time.monotonic()
        page = None
        try:
            await asyncio.wait_for(ctx.shutdown_requested.wait(), timeout=.25)
        except TimeoutError:
            pass
