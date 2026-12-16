import pytest
from hypo_agent.console.actions import digest
from hypo_agent.console.queries import trace, traces
from hypo_agent.console.tests.test_file_display import setup_file_send
from hypo_agent.schema import Delivery, new_id


@pytest.mark.parametrize('relative_path', ['adapter/report.pdf', 'capability/result/report.pdf', '人工材料/结果.pdf'])
def test_filename_display_does_not_depend_on_relative_file_path(ctx, relative_path):
    batch, file, send, _ = setup_file_send(ctx)
    file.path = relative_path
    ctx.store.files.put(file)
    send.status = 'deferred'
    ctx.store.sends.put(send)
    from hypo_agent.schema import DigestItem
    ctx.store.digest.put(DigestItem(snd_id=send.id, topic='项目', text='等你审阅',
                                   from_node='core', created_at=ctx.now()))
    assert not (ctx.store.path / 'files' / relative_path).exists()
    assert trace(ctx, batch.id).sends[0].content[0].text == file.name
    assert file.name in digest(ctx).items[0].text
    assert ctx.store.files.require(file.id).path == relative_path
    assert ctx.store.sends.require(send.id).content[0].text is None


def test_routed_batch_with_blocking_open_ask_is_waiting_ask_not_in_progress(ctx):
    batch, _, send, ask = setup_file_send(ctx)
    batch.status = 'routed'
    ctx.store.batches.put(batch)
    ctx.store.deliveries.put(Delivery(id=new_id('dlv'), trace_id=batch.id,
        node_id=ctx.nodes.director().id, events=[], expect='reply', status='finished'))
    result = traces(ctx, result='waiting_ask').items[0]
    assert result.batch.status == 'routed' and result.result == 'waiting_ask'
    assert ask.blocks.snd_id == send.id and result.has_open_asks
    assert traces(ctx, result='in_progress').items == []


@pytest.mark.parametrize('status', ['done', 'routed'])
def test_cancelled_delivery_is_failed_even_with_open_ask(ctx, status):
    batch, _, _, _ = setup_file_send(ctx)
    batch.status = status
    ctx.store.batches.put(batch)
    ctx.store.deliveries.put(Delivery(id=new_id('dlv'), trace_id=batch.id,
        node_id=ctx.nodes.director().id, events=[], expect='reply', status='cancelled'))
    result = traces(ctx, result='failed').items[0]
    assert result.batch.id == batch.id and result.result == 'failed'
    assert traces(ctx, result='waiting_ask').items == []
