import httpx
import pytest

from hypo_agent.schema import PersonProfile
from .helpers import accept, mock_effects, pump


@pytest.mark.asyncio
@pytest.mark.parametrize('attention,text,enabled,expected', [
    ('folded', '普通闲聊', True, 0), ('folded', '普通闲聊', False, 1),
    ('watch', '普通闲聊', True, 1), ('active', '普通闲聊', True, 1), ('folded', '叫一下纸艺师', True, 1),
])
async def test_attention_controls_decisions_requests(ctx, monkeypatch, attention, text, enabled, expected):
    mock_effects(ctx)
    owner = ctx.owner()
    owner.profile = PersonProfile(aliases=['纸艺师'])
    ctx.store.persons.put(owner)
    key = 'sim_qq:project-group'
    place = ctx.store.places.require(key)
    place.attention = attention
    ctx.store.places.put(place)
    cfg = ctx.config.current.judges
    cfg.skip_folded_places = enabled
    cfg.implementation, cfg.model = 'decisions', 'test'
    cfg.endpoint, cfg.api_key_env = 'https://decisions.invalid/v1/decisions', 'TEST_FOLDED_KEY'
    monkeypatch.setenv(cfg.api_key_env, 'fixture-only')
    calls = []

    def handle(req):
        calls.append(req.content)
        import json
        from hypo_agent.judge.tests.probabilities import answer
        qs = json.loads(req.content)['questions']
        return httpx.Response(200, json={'model': 'test', 'answers': [answer(q['name'], values := [c['value']
            for c in q['choices']], values[0], .9) for q in qs]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        ctx.judge.decisions.http = http
        b = await pump(ctx, await accept(ctx, text=text))
    assert len(calls) == expected
    if not expected:
        assert b.status == 'done' and b.tags.route.action == 'record_only'
        assert b.tags.route.reason == '折叠，不判断'
        assert ctx.store.events.require(b.event_ids[0]).content[0].text == text
        assert any(j.summary == '折叠，不判断' and j.detail['attention'] == 'folded'
                   for j in ctx.store.journal.list(trace_id=b.id))
        assert not ctx.store.deliveries.list(trace_id=b.id)
