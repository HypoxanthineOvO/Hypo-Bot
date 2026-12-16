import pytest
from hypo_agent.schema import ArchiveWriteArgs


@pytest.mark.asyncio
async def test_object_and_quote_details_describe_actual_write(ctx, guide_case):
    node, original, guide_args = guide_case
    card = ctx.store.objects.list()[0]
    await ctx.archive.write(ArchiveWriteArgs(kind="object", data={"id": card.id, "body": "稳定背景改动"},
        source_refs=guide_args.source_refs), node.id, "system")
    detail = ctx.store.journal.list()[-1].detail
    assert detail["kind"] == "archive_write" and detail["record_type"] == "object"
    assert detail["title"] == card.title and detail["text_summary"] == "稳定背景改动"
    assert detail["before_version"] == card.version and detail["version"] == card.version + 1
    assert detail["source_refs"] == guide_args.source_refs and detail["status"] == "applied"
    await ctx.archive.write(ArchiveWriteArgs(kind="quote", data={"text": "原话正文",
        "event_id": "evt_origin", "speaker": ctx.owner().id, "attached_to": [card.id]},
        source_refs=guide_args.source_refs), node.id, "system")
    detail = ctx.store.journal.list()[-1].detail
    assert detail["record_type"] == "quote" and detail["text_summary"] == "原话正文"
    assert detail["attached_to"] == [card.id] and detail["source_refs"] == guide_args.source_refs


@pytest.mark.asyncio
async def test_guide_update_details_include_old_and_new_versions(ctx, guide_case):
    director, old, args = guide_case
    result = await ctx.archive.write(args, director.id, "system", notify=False)
    assert result.status == "applied" and not ctx.store.asks.list()
    records = [e for e in ctx.store.journal.list() if e.module == "F4" and e.detail.get("record_type") == "guide"]
    assert len(records) == 1
    detail = records[0].detail
    assert detail["before_version"] == old.version and detail["version"] == old.version + 1
    assert detail["title"] == args.data["title"] and detail["text_summary"] == args.data["body"]
    assert detail["applies_to"] == "all" and detail["source_refs"] == args.source_refs
