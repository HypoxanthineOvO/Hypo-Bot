import pytest
from hypo_agent.schema import RawEvent, Place, Sender, now
from hypo_agent.console.queries import trace
from hypo_agent.console.stream import journal_stream


async def legacy_trace(ctx):
    raw = RawEvent(dedup_key="sim_qq:legacy-ui", occurred_at=now(), seen_from="assistant", from_self=False,
        place=Place(id="project-group", kind="group", title="项目群"),
        sender=Sender(account="ui-new-visitor-42", display_name="新群友"), content=[])
    event = (await ctx.inbox.accept("sim_qq", [raw]))[0]
    cursor = ctx.store.db.execute("SELECT MAX(rowid) FROM journal").fetchone()[0]
    entry = ctx.entry(event.bat_id, "D1", "session_output", "legacy")
    entry.summary = "junior-qq 和 ui-new-visitor-42 的会话输出"
    entry.detail = {"query": "ui-new-visitor-42", "text": "junior-qq"}
    # 模拟升级前已经落盘的原始流水账，绕过新的写入保护。
    ctx.store.db.execute("INSERT INTO journal(id,data) VALUES(?,?)", (entry.id, entry.model_dump_json()))
    return event.bat_id, cursor


@pytest.mark.asyncio
async def test_console_detail_redacts_unknown_trace_accounts(ctx):
    bat_id, _ = await legacy_trace(ctx)
    response = trace(ctx, bat_id).model_dump_json()
    assert "junior-qq" not in response and "ui-new-visitor-42" not in response
    assert "学弟小王" in response and "未登记的人" in response


@pytest.mark.asyncio
async def test_console_sse_redacts_unknown_trace_accounts(ctx):
    _, cursor = await legacy_trace(ctx)
    class Connected:
        async def is_disconnected(self):
            return False
    stream = journal_stream(ctx, Connected(), cursor)
    try:
        assert await anext(stream) == ": connected\n\n"
        message = await anext(stream)
        assert "junior-qq" not in message and "ui-new-visitor-42" not in message
        assert "学弟小王" in message and "未登记的人" in message
    finally:
        await stream.aclose()
