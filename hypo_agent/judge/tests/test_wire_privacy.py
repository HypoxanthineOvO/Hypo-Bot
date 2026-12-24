import json
from datetime import timedelta

import httpx
import pytest

from hypo_agent.config.models import JudgeRouteConfig
from hypo_agent.judge.decisions import Decisions, MAX_REQUEST_BYTES, build_request, node_wire_id
from hypo_agent.judge.inputs import BatchJudgeContext, MessageContext, TEXT_CHARS, HISTORY_CHARS, build_batch_questions
from hypo_agent.schema import AgentError, NodeCard
from .probabilities import answer


@pytest.mark.asyncio
@pytest.mark.parametrize('merged', [True, False])
async def test_full_decisions_request_sanitizes_custom_fields_and_redacts_text(ctx, monkeypatch, merged):
    cfg = ctx.config.current.judges
    cfg.model, cfg.endpoint = 'mock', 'https://decisions.invalid'
    cfg.api_key_env = 'TEST_WIRE_PRIVACY'
    cfg.context_fields = ['history', 'place', 'speaker']
    cfg.history_limit = 10
    cfg.merge_owner_node = merged
    monkeypatch.setenv(cfg.api_key_env, 'test-only')
    sensitive = ('wxid_test99', '12345678901@chatroom', '13912345678', 'me@example.invalid', 'fixture-contact')
    text = ' '.join(sensitive) + ' 最晚 2026-12-07 17:30 前交付 '
    long = '试' * 3000
    nodes = (NodeCard(id='nd_wxid_test99', name='名字 me@example.invalid', scope=f'范围：{long}', kind='manager'),
             NodeCard(id='nd_y', name='测试组织', scope='发送至13912345678', kind='manager'))
    cfg.owner_node_notes = {nodes[0].id: '内容 wxid_test99', nodes[1].id: long}
    messages = tuple(MessageContext(text + long, sender_name='wxid_test99') for _ in range(20))
    batch = BatchJudgeContext('\n'.join(m.text for m in messages), messages, place_kind='group',
        place_title='12345678901@chatroom', history=messages, candidates=nodes, private_accounts=frozenset({'fixture-contact'}))
    plan = build_batch_questions(batch, cfg)
    bodies = []

    def handle(req):
        bodies.append(req.content)
        data = json.loads(req.content)
        answers = [answer(q['name'], options := [c['value'] for c in q['choices']], options[0], .9)
                   for q in data['questions']]
        return httpx.Response(200, json={'model': cfg.model, 'answers': answers})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        results = {}
        for call in (plan.matter, plan.ownership):
            if call:
                results.update(await Decisions(http).judge_many(call.ids, call.inputs, cfg))
    assert results['owner_node'].choice == nodes[0].id
    assert results['owner_node'].scores[0].option == nodes[0].id
    for body in bodies:
        assert len(body) <= MAX_REQUEST_BYTES and not any(v.encode() in body for v in sensitive)
        data = json.loads(body)
        inputs = json.loads(data['input'])
        assert '2026-12-07 17:30' in inputs['text'] and len(inputs['text']) <= TEXT_CHARS
        if 'history' in inputs:
            assert len(inputs['history']) <= HISTORY_CHARS
            assert '2026-12-07 17:30' in inputs['history']
        if 'candidates' in inputs:
            assert inputs['candidates'][0]['id'] == node_wire_id(nodes[0].id)
            assert inputs['candidates'][0]['name'] == '名字 [邮箱]' and '[已截断' in inputs['candidates'][0]['scope']
            assert inputs['candidates'][1]['scope'] == '发送至[手机号]'
            owner = next(q for q in data['questions'] if q['name'] == 'owner_node')
            assert owner['choices'][0]['value'] == node_wire_id(nodes[0].id)
            assert all('[已截断' in opt['description'] or len(opt['description']) <= 2000 for opt in owner['choices'])


def test_oversized_requests_refused_before_transport(ctx):
    with pytest.raises(AgentError, match='长度上限'):
        build_request(('matter',), {'text': '过' * MAX_REQUEST_BYTES}, ctx.config.current.judges)


@pytest.mark.parametrize("gemini_primary", [False, True])
def test_gemini_bounds_large_redacted_text_and_history_with_bounded_legacy_projection(ctx, gemini_primary):
    cfg = ctx.config.current.judges
    cfg.model = "gemini-decision-1"
    cfg.context_fields = ["history"]
    if gemini_primary:
        cfg.implementation = "gemini_decisions"
    else:
        cfg.implementation = "decisions"
        cfg.fallbacks = [JudgeRouteConfig(implementation="gemini_decisions",
            endpoint="https://fixture.invalid/v1beta/decisions", model=cfg.model, api_key_env="TEST_KEY")]
    secret = "me@example.invalid"
    original = f"起始 {secret} " + "长" * 35_000 + " 结尾"
    earlier = f"前文 {secret} " + "史" * 35_000 + " 前文结尾"
    now = ctx.now()
    messages = (MessageContext(original, at=now),)
    history = (MessageContext(earlier, at=now - timedelta(minutes=1)),)
    batch = BatchJudgeContext(original, messages, history=history)
    plan = build_batch_questions(batch, cfg).matter
    _, gemini = build_request(plan.ids, plan.inputs, cfg, gemini=True)
    assert secret.encode() not in gemini
    public = json.loads(json.loads(gemini)["input"])
    assert len(public["text"]) <= 8000 and public["text"].startswith("起始 [邮箱]")
    assert "[已截断" in public["text"]
    assert "前文 [邮箱]" in public["history"] and "[已截断" in public["history"]
    assert len(public["history"].split("：")[-1]) <= 2000

    _, legacy = build_request(plan.ids, plan.inputs, cfg)
    public = json.loads(json.loads(legacy)["input"])
    assert len(legacy) <= MAX_REQUEST_BYTES and secret.encode() not in legacy
    assert len(public["text"]) <= TEXT_CHARS and "[已截断" in public["text"]
    assert len(public["history"]) <= HISTORY_CHARS and "[已截断" in public["history"]


def test_gemini_history_prefers_recent_messages_within_total_budget(ctx):
    cfg = ctx.config.current.judges
    cfg.implementation = "gemini_decisions"
    cfg.context_fields = ["history"]
    cfg.history_limit = 20
    history = tuple(MessageContext(f"记录{i} " + "史" * 3000) for i in range(20))
    batch = BatchJudgeContext("本批", (MessageContext("本批"),), history=history)
    result = build_batch_questions(batch, cfg).matter.inputs["history"]
    assert len(result) <= 12000 and "记录19 " in result and "记录0 " not in result
    assert "已显示" in result and "已截断" in result
