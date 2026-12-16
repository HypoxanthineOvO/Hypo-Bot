from hypo_agent.console.facets import facets
from hypo_agent.console.queries import traces
from hypo_agent.console.tests.test_display_fixes import internal_batch


def test_director_is_listed_once_and_matches_both_references(ctx):
    director = ctx.nodes.director()
    actual = internal_batch(ctx, {'type': 'schedule', 'to': director.id})
    alias = internal_batch(ctx, {'type': 'schedule', 'to': 'director'})
    internal_batch(ctx, {'type': 'digest', 'to': 'core'})
    options = facets(ctx).nodes
    assert sum(item.name == director.name for item in options) == 1
    assert any(item.id == director.id for item in options)
    assert all(item.id != 'director' for item in options)
    expected = {actual.id, alias.id}
    assert {item.batch.id for item in traces(ctx, node=director.id).items} == expected
    assert {item.batch.id for item in traces(ctx, node='director').items} == expected
    first = traces(ctx, node=director.id, limit=1)
    assert first.next_before
    second = traces(ctx, node=director.id, limit=1, before=first.next_before)
    assert {first.items[0].batch.id, second.items[0].batch.id} == expected
    assert second.next_before is None
