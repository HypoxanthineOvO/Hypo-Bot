from unittest.mock import AsyncMock
import pytest
from hypo_agent.schema import RouteDetail
from .helpers import accept, mock_effects, pump
from .test_unjudged import batch_for


@pytest.mark.asyncio
@pytest.mark.parametrize("number", range(1, 8))
async def test_every_b4_route_lists_all_rules_with_only_selected_rule_matched(ctx, number):
    mock_effects(ctx)
    if number == 1:
        ctx.core_handlers["rule-detail"] = AsyncMock()
        event = await ctx.inbox.internal("timer", "test:all-route-rules", {"to": "core", "type": "rule-detail"})
        batch = ctx.store.batches.require(event.bat_id)
    elif number == 2:
        batch = await accept(ctx, channel="console", place="owner", kind="direct")
    elif number == 3:
        batch = await accept(ctx)
    elif number == 4:
        batch = await accept(ctx, text="帮我处理任务", place="unbound-place")
    elif number == 5:
        ctx.config.current.routing.needs_action_threshold = .99
        batch = await accept(ctx)
    else:
        ctx.config.current.runtime.retries = 0
        ctx.judge.set_available(False)
        batch = batch_for(ctx, "assistant" if number == 6 else "ordinary", True)
    batch = await pump(ctx, batch)
    entries = ctx.store.journal.list(trace_id=batch.id, module="B4", action="route")
    assert entries
    for entry in entries:
        detail = RouteDetail.model_validate(entry.detail)
        assert detail.rule_number == number
        assert [rule.number for rule in detail.rules] == list(range(1, 8))
        assert all(rule.text.strip() for rule in detail.rules)
        assert [rule.number for rule in detail.rules if rule.matched] == [number]
        assert detail.rule_text == detail.rules[number - 1].text
        assert "其余" in detail.rules[4].text and "流水账" in detail.rules[4].text
        assert "私聊" in detail.rules[5].text and "提到助手" in detail.rules[5].text
        assert "提到本人" in detail.rules[5].text and "不等补判" in detail.rules[5].text
    for entry in ctx.store.journal.list(trace_id=batch.id, module="B3", action="route"):
        detail = RouteDetail.model_validate(entry.detail)
        assert detail.rules == [] and detail.rule_number is None


@pytest.mark.asyncio
async def test_judged_ownership_does_not_list_b4_rules(ctx):
    mock_effects(ctx)
    batch = await pump(ctx, await accept(ctx, place="unbound-group"))
    entries = ctx.store.journal.list(trace_id=batch.id, module="B3", action="route")
    assert len(entries) == 1
    detail = RouteDetail.model_validate(entries[0].detail)
    assert detail.rules == [] and detail.rule_number is None
    assert detail.target is not None
    assert len(RouteDetail.model_validate(ctx.store.journal.list(
        trace_id=batch.id, module="B4", action="route")[0].detail).rules) == 7
