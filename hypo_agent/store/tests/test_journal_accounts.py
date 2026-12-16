import pytest
from hypo_agent.schema import Content, RawEvent, Place, Sender, now


async def unknown_event(ctx):
    raw = RawEvent(dedup_key="sim_qq:privacy", occurred_at=now(), seen_from="assistant", from_self=False,
        place=Place(id="project-group", kind="group", title="项目群"),
        sender=Sender(account="unknown-privacy-42", display_name="新群友"), content=[Content(type="text", text="测试")])
    return (await ctx.inbox.accept("sim_qq", [raw]))[0]


@pytest.mark.asyncio
async def test_context_and_journal_put_redact_account_strings(ctx):
    event = await unknown_event(ctx)
    entry = ctx.entry(event.bat_id, "D1", "tool_call", "junior-qq 联系了 unknown-privacy-42",
        detail={"arguments": {"query": "junior-qq", "text": "unknown-privacy-42"},
                "body": ["junior-qq", {"unknown-privacy-42": "unknown-privacy-42"}]})
    ctx.store.journal.put(entry)
    saved = ctx.store.journal.require(entry.id)
    raw = ctx.store.db.execute("SELECT data FROM journal WHERE id=?", (entry.id,)).fetchone()[0]
    assert "junior-qq" not in raw and "unknown-privacy-42" not in raw
    assert "学弟小王" in saved.summary and "未登记的人" in saved.summary
    direct = entry.model_copy(update={"id": "jr_direct", "summary": "junior-qq",
        "detail": {"query": "unknown-privacy-42"}})
    ctx.store.journal.put(direct)
    assert "junior-qq" not in ctx.store.journal.require(direct.id).model_dump_json()
    assert "unknown-privacy-42" not in ctx.store.journal.require(direct.id).model_dump_json()


@pytest.mark.asyncio
async def test_account_replacement_does_not_change_larger_identifiers(ctx):
    event = await unknown_event(ctx)
    text = "prefixjunior-qq junior-qq-extra user.junior-qq junior-qq@example.test"
    entry = ctx.entry(event.bat_id, "D1", "session_output", text,
                      detail={"text": "发给 junior-qq。最后是 unknown-privacy-42."})
    ctx.store.journal.put(entry)
    saved = ctx.store.journal.require(entry.id)
    assert saved.summary == text
    assert saved.detail["text"] == "发给 学弟小王。最后是 未登记的人."
