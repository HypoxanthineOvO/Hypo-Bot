import asyncio
import json
import pytest
from hypo_agent.console.readonly import read_console
from hypo_agent.console.stream import _stream_page, cursor_row, journal_stream, open_stream_page
from hypo_agent.schema import AgentError


class Connection:
    async def is_disconnected(self):
        return False


@pytest.mark.asyncio
async def test_stream_resumes_by_commit_order_and_sanitizes(ctx):
    first = ctx.log('system', 'H2', 'error', '第一条')
    second = ctx.log('system', 'H2', 'error', '第二条', detail={'account': '原始账号'})
    stream = journal_stream(ctx, Connection(), cursor_row(ctx, first.id))
    assert await anext(stream) == ': connected\n\n'
    message = await anext(stream)
    assert f'id: {second.id}' in message and 'event: journal' in message
    data = json.loads(message.split('data: ', 1)[1])
    assert data['detail']['account'] == ''
    third = ctx.entry('system', 'H2', 'error', '较早业务时间的后来记录')
    third.at = first.at
    ctx.store.journal.put(third)
    message = await asyncio.wait_for(anext(stream), timeout=1)
    assert f'id: {third.id}' in message
    await stream.aclose()
    assert cursor_row(ctx, None) == 0
    with pytest.raises(AgentError):
        cursor_row(ctx, 'missing')


@pytest.mark.asyncio
async def test_stream_reads_beyond_repository_default_limit(ctx):
    entry = ctx.entry('system', 'H2', 'error', '旧记录')
    with ctx.store.transaction():
        for index in range(10005):
            entry.id = f'jr_test_{index}'
            ctx.store.db.execute('INSERT INTO journal(id,data) VALUES(?,?)',
                                 (entry.id, entry.model_dump_json()))
    stream = journal_stream(ctx, Connection(), cursor_row(ctx, 'jr_test_10000'))
    await anext(stream)
    for index in range(10001, 10005):
        assert f'id: jr_test_{index}\n' in await anext(stream)
    await stream.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('after_first', [False, True])
async def test_stream_stops_on_early_shutdown_before_lifespan(ctx, after_first):
    cursor = ctx.store.journal.list()[-1].id
    first = ctx.log('system', 'H2', 'error', '停机前第一条')
    ctx.log('system', 'H2', 'error', '停机前第二条')
    stream = journal_stream(ctx, Connection(), cursor_row(ctx, cursor))
    try:
        assert await anext(stream) == ': connected\n\n'
        if after_first:
            assert f'id: {first.id}\n' in await anext(stream)
        ctx.shutdown_requested.set()
        assert not ctx.stopping.is_set()
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(stream), 1)
    finally:
        await stream.aclose()


@pytest.mark.asyncio
async def test_stream_latest_cursor_emits_only_tail_entry(ctx):
    ctx.store.db.execute('DELETE FROM journal')
    assert cursor_row(ctx, 'latest') == 0

    first = ctx.log('system', 'H2', 'error', '早期记录')
    second = ctx.log('system', 'H2', 'error', '最新记录')
    stream = journal_stream(ctx, Connection(), cursor_row(ctx, 'latest'))
    assert await anext(stream) == ': connected\n\n'
    message = await anext(stream)
    assert f'id: {second.id}\n' in message
    assert first.id not in message

    third = ctx.log('system', 'H2', 'error', '后续记录')
    next_message = await asyncio.wait_for(anext(stream), timeout=1)
    assert f'id: {third.id}\n' in next_message
    await stream.aclose()


async def test_stream_does_not_emit_rolled_back_row_and_resumes_at_reused_rowid(ctx, monkeypatch):
    from hypo_agent.console import stream as stream_module

    head = ctx.log('system', 'H2', 'error', '已提交')
    rowid, page = await read_console(ctx, open_stream_page, head.id)
    stream = journal_stream(ctx, Connection(), rowid, page)
    scanned = asyncio.Event()
    rolled_back = ctx.entry('system', 'H2', 'error', '回滚记录')
    scanned_pages = []

    async def observe_scan(ctx, query, cursor):
        assert query is _stream_page
        result = await read_console(ctx, query, cursor)
        scanned_pages.append(result)
        scanned.set()
        return result

    monkeypatch.setattr(stream_module, 'read_console', observe_scan)
    assert await anext(stream) == ': connected\n\n'
    next_message = asyncio.create_task(anext(stream))
    try:
        with pytest.raises(RuntimeError, match='rollback'):
            with ctx.store.transaction():
                ctx.store.journal.put(rolled_back)
                uncommitted_rowid = cursor_row(ctx, rolled_back.id)
                latest_rowid, latest_page = await read_console(ctx, open_stream_page, 'latest')
                assert latest_rowid == rowid - 1
                assert f'id: {head.id}\n' in latest_page[-1][1]
                with pytest.raises(AgentError):
                    await read_console(ctx, open_stream_page, rolled_back.id)
                await asyncio.wait_for(scanned.wait(), timeout=2)
                assert scanned_pages == [[]]
                assert not next_message.done()
                raise RuntimeError('rollback')

        committed = ctx.log('system', 'H2', 'error', '复用行号的已提交记录')
        assert cursor_row(ctx, committed.id) == uncommitted_rowid
        assert f'id: {committed.id}\n' in await asyncio.wait_for(next_message, timeout=2)
    finally:
        next_message.cancel()
        await asyncio.gather(next_message, return_exceptions=True)
        await stream.aclose()
