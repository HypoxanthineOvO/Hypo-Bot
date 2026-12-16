from hypo_agent.console.presentation import Presentation, asks
from hypo_agent.console.queries import traces, trace
from hypo_agent.console.readonly import read_console
from hypo_agent.schema import *
from hypo_agent.store.repository import Repository


def make_event(ctx, batch, person=None):
    person = person or ctx.owner()
    account = person.accounts[0]
    event = Event(id=new_id('evt'), kind='message', dedup_key='渠道原始消息',
        occurred_at=ctx.now(), received_at=ctx.now(), channel_id=account.channel_id,
        place=Place(id='private-account', title='测试私聊', kind='direct'),
        sender=Sender(account=account.account, display_name='渠道昵称'),
        content=[Content(type='text', text='进展如何')], bat_id=batch.id)
    ctx.store.events.put(event)
    batch.event_ids.append(event.id)
    ctx.store.batches.put(batch)
    return event


def test_event_privacy_and_original_untouched(ctx):
    batch = Batch(id=new_id('bat'), place_key='internal', event_ids=[], opened_at=ctx.now(), status='done')
    event = make_event(ctx, batch)
    result = trace(ctx, batch.id)
    assert result.events[0].sender.account == ''
    assert result.events[0].sender.display_name == ctx.owner().name
    assert result.events[0].dedup_key == '渠道原始消息'
    assert result.events[0].place.id == ''
    assert ctx.store.events.require(event.id).sender.account == event.sender.account
    assert ctx.store.events.require(event.id).dedup_key == '渠道原始消息'
    assert traces(ctx, person=ctx.owner().id).items[0].batch.id == batch.id


def test_human_context_and_journal_detail(ctx):
    owner = ctx.owner()
    node = ctx.nodes.director()
    entry = ctx.entry('system', 'E2', 'ask', '请示你', detail={
        'who': owner.id, 'node': node.id, 'nested': {'account': '不要显示'}})
    safe = Presentation(ctx).model(entry)
    assert safe.detail == {'who': owner.id, 'node': node.id, 'nested': {'account': ''}}
    assert entry.detail['who'] == owner.id


def test_unknown_ask_status_rejected(ctx):
    import pytest
    with pytest.raises(AgentError) as error:
        asks(ctx, 'wrong')
    assert error.value.error.code == 'invalid_request'


def test_unknown_account_and_raw_place_are_not_names(ctx):
    batch = Batch(id=new_id('bat'), place_key='internal', event_ids=[], opened_at=ctx.now(), status='done')
    event = make_event(ctx, batch)
    event.sender.account = event.sender.display_name = '未登记的原始账号'
    event.place.id = event.place.title = '渠道原始会话号'
    safe = Presentation(ctx).model(event)
    assert safe.sender.account == '' and safe.sender.display_name == '未登记的人'
    assert safe.place.id == '' and safe.place.title == '未登记的私聊'
    assert Presentation(ctx).text('发给' + ctx.owner().id) == '发给' + ctx.owner().name
    assert Presentation(ctx).text('处理ask_not_found') == '处理相关请示'


async def test_presentation_reuses_directory_across_worker_reads_and_invalidates(ctx, monkeypatch):
    from threading import get_ident

    main = get_ident()
    calls = []
    list_rows = Repository.list

    def track(repo, **kwargs):
        if repo.table in {'persons', 'nodes', 'places'}:
            calls.append((repo.table, get_ident()))
        return list_rows(repo, **kwargs)

    monkeypatch.setattr(Repository, 'list', track)
    node = ctx.nodes.director()
    calls.clear()

    def render(view):
        presentation = Presentation(view)
        name = presentation.text(node.id)
        presentation.names[node.id] = '当前响应临时名字'
        return name

    assert await read_console(ctx, render) == node.name
    assert await read_console(ctx, render) == node.name
    assert [table for table, _ in calls] == ['persons', 'nodes', 'places']
    assert all(worker != main for _, worker in calls)
    ctx.store.nodes.put(node.model_copy(update={'name': '新主任名称'}))
    assert await read_console(ctx, render) == '新主任名称'
    assert [table for table, _ in calls[3:]] == ['persons', 'nodes', 'places']


async def test_presentation_does_not_poison_cache_during_uncommitted_write(ctx):
    node = ctx.nodes.director()
    old_name = node.name
    new_name = '事务提交后的新主任名称'

    def read_both(view):
        return view.store.nodes.require(node.id).name, Presentation(view).text(node.id)

    with ctx.store.transaction():
        ctx.store.nodes.put(node.model_copy(update={'name': new_name}))
        # Overlapping readonly snapshot must still see old committed name and must not cache it as new.
        assert await read_console(ctx, read_both) == (old_name, old_name)

    # After commit, consecutive readonly requests must both see the newly committed name.
    assert await read_console(ctx, read_both) == (new_name, new_name)
    assert await read_console(ctx, read_both) == (new_name, new_name)
