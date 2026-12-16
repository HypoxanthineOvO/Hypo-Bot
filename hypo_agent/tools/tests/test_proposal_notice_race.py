from unittest.mock import AsyncMock

import pytest

from hypo_agent.schema import PeopleProposeArgs, new_id
from hypo_agent.tools.proposals import people


async def test_people_direct_write_commits_without_notice(ctx, active_delivery, monkeypatch):
    node, delivery = active_delivery
    notice = AsyncMock()
    monkeypatch.setattr(ctx.gate, "send_ask_notice", notice)
    args = PeopleProposeArgs(draft={"name": "新同事", "global_level": 3, "confirmed_by_owner": True}, reason="测试")
    result = await people(ctx, node, delivery, args)
    assert result.status == "applied" and result.ask_id is None
    person = ctx.store.persons.require(result.id)
    assert person.global_level == 3 and person.confirmed_by_owner
    assert not ctx.store.asks.list()
    notice.assert_not_awaited()


async def test_people_direct_write_rolls_back_with_outer_transaction(ctx, active_delivery):
    node, delivery = active_delivery
    args = PeopleProposeArgs(draft={"name": "新同事", "global_level": 3}, reason="测试")
    ask_id = new_id("ask")
    with pytest.raises(RuntimeError, match="回滚测试"):
        with ctx.store.transaction():
            result = await people(ctx, node, delivery, args, ask_id=ask_id, notify=False)
            assert ctx.store.persons.require(result.id).global_level == 3
            raise RuntimeError("回滚测试")
    assert ctx.store.persons.get(result.id) is None
    assert not ctx.store.asks.list()
