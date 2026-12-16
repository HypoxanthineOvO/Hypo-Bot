import pytest
from test_members import joined


@pytest.mark.asyncio
@pytest.mark.parametrize("title,prefix", [
    ("想法群", "想法群"),
    ("GPU 项目群", "GPU 项目群"),
    ("GPU", "GPU "),
    ("项目组2", "项目组2 "),
    ("GPU）", "GPU）"),
])
async def test_member_event_and_journal_use_correct_title_spacing(ctx, adapter_mock, title, prefix):
    incoming = joined(ctx)
    incoming.place.title = title
    event = (await ctx.inbox.accept("sim_qq", [incoming]))[0]
    assert not ctx.store.asks.list()
    assert not adapter_mock.sent
    summary = f"{prefix}有新成员加入，这个群的可见等级降为公开"
    assert event.payload["summary"] == summary
    entry = next(entry for entry in ctx.store.journal.list(trace_id=event.bat_id)
                 if entry.module == "A3" and entry.action == "accept")
    assert entry.summary == f"{prefix}新成员加入"
    assert entry.detail["place"]["name"] == title
    assert entry.detail["previous_level"] == 2 and entry.detail["new_level"] == 0
