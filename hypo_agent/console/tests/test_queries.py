from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest
from hypo_agent.console.queries import traces, trace, facets
from hypo_agent.console.health import overview
from hypo_agent.console.readonly import read_console
from hypo_agent.schema import Batch, Event, JournalEntry, new_id


def test_trace_cursor_and_facets(ctx):
    for index in range(3):
        batch = Batch(id=new_id("bat"), place_key="internal", event_ids=[],
                      opened_at=ctx.now(), status="done")
        ctx.store.batches.put(batch, ctx.entry(batch.id, "B4", "route", f"第 {index} 批完成"))
    first = traces(ctx, limit=2)
    assert len(first.items) == 2 and first.next_before
    assert len(traces(ctx, before=first.next_before, limit=2).items) == 1
    assert trace(ctx, first.items[0].batch.id).journal
    assert facets(ctx).persons[0].name == "你本人"


@pytest.mark.asyncio
async def test_overview_reports_real_system_errors(ctx):
    import httpx
    async def unavailable(request):
        raise httpx.ConnectError("测试适配器离线")
    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(unavailable))
    ctx.log("system", "core", "error", "配置校验失败", outcome="failed", detail={"file": "routing.yaml"})
    result = await overview(ctx)
    assert result.config_version == ctx.config.version
    assert result.system_journal[-1].summary == "配置校验失败"
    assert len(result.modules) >= 30
    assert all(not adapter.ok for adapter in result.adapters)


async def test_trace_page_decodes_only_selected_batches_and_related_rows(ctx, monkeypatch):
    start = ctx.now()
    store = ctx.store
    journal = ctx.entry('bat_unrelated', 'A3', 'accept', '无关流水')
    with store.transaction():
        for number in range(401):
            batch_id, event_id = f'bat_page_{number:04}', f'evt_page_{number:04}'
            opened = start + timedelta(seconds=number)
            event = Event(id=event_id, kind='timer', dedup_key=event_id, occurred_at=opened,
                          received_at=opened, payload={'to': 'core', 'type': 'digest'}, bat_id=batch_id)
            batch = Batch(id=batch_id, place_key='internal', event_ids=[event_id],
                          opened_at=opened, status='done')
            store.events.put(event)
            store.batches.put(batch)
            ctx.log(batch_id, 'B4', 'route', '批次流水')
        for number in range(10_000):
            journal.id = f'jr_unrelated_{number}'
            store.db.execute('INSERT INTO journal(id,data) VALUES(?,?)', (journal.id, journal.model_dump_json()))

    decoded = Counter()

    def count(model):
        decode = model.model_validate_json

        def tracked(raw, *args, **kwargs):
            decoded[model.__name__] += 1
            return decode(raw, *args, **kwargs)

        monkeypatch.setattr(model, 'model_validate_json', tracked)

    for model in (Batch, Event, JournalEntry):
        count(model)
    page = await read_console(ctx, traces, limit=20)
    assert [item.batch.id for item in page.items] == [f'bat_page_{number:04}' for number in range(400, 380, -1)]
    assert page.next_before == 'bat_page_0381'
    assert decoded == {'Batch': 21, 'Event': 21, 'JournalEntry': 21}


async def test_sparse_trace_result_slides_past_multiple_windows(ctx):
    start = ctx.now()
    for number in range(401):
        ctx.store.batches.put(Batch(id=f'bat_sparse_{number:04}', place_key='internal', event_ids=[],
            opened_at=start + timedelta(seconds=number), status='failed' if number in {2, 151, 399} else 'done'))
    first = await read_console(ctx, traces, result='failed', limit=2)
    assert [item.batch.id for item in first.items] == ['bat_sparse_0399', 'bat_sparse_0151']
    assert first.next_before == 'bat_sparse_0151'
    last = await read_console(ctx, traces, before=first.next_before, result='failed', limit=2)
    assert [item.batch.id for item in last.items] == ['bat_sparse_0002']
    assert last.next_before is None


def test_trace_cursor_orders_equal_instants_and_microseconds_across_offsets(ctx):
    instant = datetime(2026, 3, 1, 23, 59, 59, 1, tzinfo=timezone.utc)
    for id, at in (
        ('bat_z', instant.astimezone(timezone(timedelta(hours=-19)))),
        ('bat_y', instant.astimezone(timezone(timedelta(hours=8)))),
        ('bat_a', instant + timedelta(microseconds=1)),
    ):
        ctx.store.batches.put(Batch(id=id, place_key='internal', event_ids=[], opened_at=at, status='done'))
    ids = []
    before = None
    while True:
        page = traces(ctx, before=before, limit=1)
        ids.extend(item.batch.id for item in page.items)
        before = page.next_before
        if before is None:
            break
    assert ids == ['bat_a', 'bat_z', 'bat_y']
