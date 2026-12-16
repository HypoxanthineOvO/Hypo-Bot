import json
import pytest
from hypo_agent.schema import LookupDetail, RouteDetail
from .helpers import accept, mock_effects, pump
from .test_unjudged import batch_for


def details(ctx, batch, module, model):
    return [model.model_validate(j.detail) for j in ctx.store.journal.list(trace_id=batch.id, module=module)
            if j.action in ("lookup", "route")]


@pytest.mark.asyncio
async def test_lookup_is_display_safe_and_levels_have_actual_sources(ctx):
    mock_effects(ctx)
    known = await pump(ctx, await accept(ctx))
    lookup = details(ctx, known, "B1", LookupDetail)[0]
    assert lookup.person.name == "学弟小王" and lookup.account_display == "学弟小王"
    assert lookup.level == 2 and lookup.level_source == "relation"
    assert lookup.relation_node.name == "GPU 模拟器项目" and lookup.confirmed_by_owner
    assert "junior-qq" not in json.dumps(lookup.model_dump())
    stranger = await pump(ctx, await accept(ctx, account="not-in-roster"))
    unknown = details(ctx, stranger, "B1", LookupDetail)[0]
    assert unknown.person is None and unknown.account_display == "未登记的人"
    assert unknown.level_source == "unknown" and unknown.level == 0
    assert not unknown.confirmed_by_owner and not unknown.is_owner
    other = await pump(ctx, await accept(ctx, place="unbound-group"))
    assert details(ctx, other, "B1", LookupDetail)[0].level_source == "global"


@pytest.mark.asyncio
async def test_ownership_and_routing_details_match_used_thresholds(ctx):
    mock_effects(ctx)
    batch = await pump(ctx, await accept(ctx, place="unbound-group"))
    ownership = details(ctx, batch, "B3", RouteDetail)[0]
    assert ownership.target.name == "GPU 模拟器项目"
    assert ownership.checks[0].value == .9 and ownership.checks[0].threshold == ctx.config.current.routing.direct_threshold
    route = details(ctx, batch, "B4", RouteDetail)[0]
    assert route.rule_number == 3 and route.action == "direct"
    checks = {c.name: c for c in route.checks}
    assert checks["需要处理"].value == .95 and checks["需要处理"].threshold == .7 and checks["需要处理"].met
    assert checks["归属把握"].value == .9 and checks["归属把握"].threshold == .8
    ctx.config.current.routing.needs_action_threshold = .99
    following = await pump(ctx, await accept(ctx, place="unbound-group"))
    changed = details(ctx, following, "B4", RouteDetail)[0]
    assert changed.rule_number == 5 and changed.action == "record_only"
    assert next(c for c in changed.checks if c.name == "需要处理").threshold == .99
    bound = await pump(ctx, await accept(ctx))
    binding = details(ctx, bound, "B3", RouteDetail)[0]
    assert "绑定" in binding.rule_text and binding.checks[0].name == "场所固定绑定"
    assert binding.checks[0].value is None and binding.target.name == "GPU 模拟器项目"


@pytest.mark.asyncio
async def test_unjudged_and_hold_routes_have_no_invented_probabilities(ctx):
    mock_effects(ctx)
    ctx.config.current.runtime.retries = 0
    ctx.judge.set_available(False)
    unjudged = await pump(ctx, batch_for(ctx, "assistant", True))
    detail = details(ctx, unjudged, "B4", RouteDetail)[0]
    assert detail.rule_number == 6 and detail.unjudged and detail.target.name == "GPU 模拟器项目"
    assert all(c.value is None and c.threshold is None for c in detail.checks)
    held = await pump(ctx, batch_for(ctx, "ordinary", True))
    hold = details(ctx, held, "B4", RouteDetail)[0]
    assert hold.rule_number == 7 and hold.action == "hold" and not hold.unjudged


@pytest.mark.asyncio
async def test_internal_owner_and_unclear_route_numbers_match_decisions(ctx):
    from unittest.mock import AsyncMock
    mock_effects(ctx)
    ctx.core_handlers["digest"] = AsyncMock()
    event = await ctx.inbox.internal("timer", "test:detail-core", {"to": "core", "type": "digest"})
    internal = await pump(ctx, ctx.store.batches.require(event.bat_id))
    route = details(ctx, internal, "B4", RouteDetail)[0]
    assert route.rule_number == 1 and route.action == "core" and route.target.name == "核心程序"
    assert route.checks == []
    owner = await pump(ctx, await accept(ctx, channel="console", place="owner", kind="direct"))
    lookup = details(ctx, owner, "B1", LookupDetail)[0]
    assert lookup.is_owner and lookup.level_source == "owner" and lookup.level == 4
    route = details(ctx, owner, "B4", RouteDetail)[0]
    assert route.rule_number == 2 and route.action == "director" and route.target.name == "主任"
    unclear = await pump(ctx, await accept(ctx, text="帮我处理任务", place="unbound-place"))
    route = details(ctx, unclear, "B4", RouteDetail)[0]
    assert route.rule_number == 4 and route.action == "director"
