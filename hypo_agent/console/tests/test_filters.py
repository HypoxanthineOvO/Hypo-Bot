from datetime import timedelta
import pytest
from hypo_agent.console.queries import traces, trace
from hypo_agent.console.summaries import result_of
from hypo_agent.schema import *


def tags(ctx, category, person, node):
    return Tags(person=PersonTag(person_id=person, known=True, level=1), from_owner=False,
        to_assistant=True, matter=Matter(category=category, about_owner=.9, needs_action=.9, urgent=0),
        owner_node=[OwnerNode(node_id=node, confidence=.9, by='binding')],
        route=Route(action='direct', node_id=node, reason='归属明确'))


def test_combined_filters_match_tags_not_only_journal_refs(ctx):
    owner, director = ctx.owner(), ctx.nodes.director()
    for index, category in enumerate(('question', 'idea', 'question', 'question')):
        batch = Batch(id=new_id('bat'), event_ids=[], place_key='internal',
            opened_at=ctx.now() + timedelta(seconds=index), status='done',
            tags=tags(ctx, category, owner.id, director.id))
        ctx.store.batches.put(batch)
        ctx.log(batch.id, 'B4', 'route', '归到主任', outcome='blocked' if index == 3 else 'ok')
    first = traces(ctx, limit=1, category='question', person=owner.id, node=director.id,
                   outcome='ok', result='record_only')
    assert len(first.items) == 1 and first.next_before
    second = traces(ctx, before=first.next_before, limit=1, category='question',
                    person=owner.id, node=director.id, outcome='ok', result='record_only')
    assert len(second.items) == 1 and second.next_before is None
    assert first.items[0].batch.id != second.items[0].batch.id
    assert not traces(ctx, category='question', outcome='blocked', node='not-a-node').items
    blocked = traces(ctx, category='question', outcome='blocked', person=owner.id, node=director.id)
    assert len(blocked.items) == 1


def test_trace_journal_and_last_time_use_business_time(ctx):
    batch = Batch(id=new_id('bat'), event_ids=[], place_key='internal', opened_at=ctx.now(), status='done')
    ctx.store.batches.put(batch)
    latest = ctx.log(batch.id, 'B4', 'route', '较新的处理')
    older = ctx.entry(batch.id, 'B1', 'lookup', '较早的处理')
    older.at -= timedelta(seconds=10)
    ctx.store.journal.put(older)
    assert trace(ctx, batch.id).journal[0].id == older.id
    assert traces(ctx).items[0].last_at == latest.at


@pytest.mark.parametrize(('status', 'expected'), [
    ('waiting_judge', 'waiting_judge'), ('closed', 'in_progress'),
    ('done', 'record_only'), ('failed', 'failed')])
def test_result_priority_for_batch(ctx, status, expected):
    batch = Batch(id=new_id('bat'), event_ids=[], place_key='internal', opened_at=ctx.now(), status=status)
    assert result_of(batch, [], [], [], []) == expected


@pytest.mark.parametrize(('send_status', 'expected'), [
    ('failed', 'failed'), ('unknown', 'failed'), ('blocked', 'blocked'),
    ('waiting_ask', 'waiting_ask'), ('sending', 'in_progress'),
    ('deferred', 'deferred'), ('dry_run', 'dry_run'), ('sent', 'sent')])
def test_result_priority_for_sends(ctx, send_status, expected):
    from types import SimpleNamespace
    batch = SimpleNamespace(status='done')
    assert result_of(batch, [], [SimpleNamespace(status=send_status)], [], []) == expected


def test_result_failure_precedes_asks_and_block_precedes_waiting_judge(ctx):
    from types import SimpleNamespace as Item
    assert result_of(Item(status='done'), [Item(status='failed')], [], [Item(status='open')], []) == 'failed'
    assert result_of(Item(status='waiting_judge'), [], [Item(status='blocked')], [], []) == 'blocked'
