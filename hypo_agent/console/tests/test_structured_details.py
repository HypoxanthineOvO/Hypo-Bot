import json
import pytest
from hypo_agent.console.presentation import Presentation
from hypo_agent.console.queries import trace
from hypo_agent.console.stream import journal_stream, cursor_row
from hypo_agent.console.tests.detail_samples import samples
from hypo_agent.schema import Batch, new_id


@pytest.mark.parametrize('index', range(10))
def test_ten_details_keep_exact_values_and_historical_names(ctx, index):
    detail = samples(ctx)[index].model_dump(mode='json')
    entry = ctx.entry('system', 'D1', 'tool_call', '一步处理', detail=detail)
    assert Presentation(ctx).model(entry).detail == detail
    assert entry.detail == detail


@pytest.mark.parametrize('detail', [
    {'summary': 'GPU未处理', 'status': 'waiting_ask', 'id': 'nd_missing', 'p': .8},
    {'kind': 'judge', 'question': '不完整的数据', 'inputs': {'id': 'ps_missing'}},
    {'kind': 'future_action', 'node': {'id': 'nd_actual', 'name': ''}},
    {'kind': ['bad', 'kind'], 'node': {'id': 'nd_actual', 'name': ''}},
])
def test_unrecognized_legacy_details_are_not_inferred_or_rewritten(ctx, detail):
    entry = ctx.entry('system', 'B2', 'judge', '只有标题', detail=detail)
    assert Presentation(ctx).model(entry).detail == detail


@pytest.mark.asyncio
async def test_trace_and_sse_both_include_complete_structured_detail(ctx):
    detail = samples(ctx)[0].model_dump(mode='json')
    batch = Batch(id=new_id('bat'), event_ids=[], place_key='internal', opened_at=ctx.now(), status='done')
    ctx.store.batches.put(batch)
    first = ctx.log(batch.id, 'A3', 'accept', '开始')
    entry = ctx.log(batch.id, 'B2', 'judge', '判断完成', detail=detail)
    assert trace(ctx, batch.id).journal[-1].detail == detail
    class Connected:
        async def is_disconnected(self):
            return False
    stream = journal_stream(ctx, Connected(), cursor_row(ctx, first.id))
    try:
        await anext(stream)
        message = await anext(stream)
        received = json.loads(message.split('data: ', 1)[1])
        assert received['id'] == entry.id and received['detail'] == detail
    finally:
        await stream.aclose()
