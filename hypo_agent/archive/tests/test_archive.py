import pytest
from hypo_agent.schema import ArchiveReadArgs, ArchiveSearchArgs, ArchiveWriteArgs


@pytest.mark.asyncio
async def test_archive_labels_and_version_history(ctx):
    node = ctx.nodes.director()
    result = await ctx.archive.read(ArchiveReadArgs(id="project-guidance"), node.id)
    assert result.item.labels == []
    matches = await ctx.archive.search(ArchiveSearchArgs(query="GPU"), node.id)
    assert matches.items
    original = ctx.store.objects.list()[0]
    args = ArchiveWriteArgs(kind="object", data={"id": original.id, "type": "project",
        "title": original.title, "body": "修订后的稳定背景"}, source_refs=["evt_source"])
    updated = await ctx.archive.write(args, node.id, "system")
    assert updated.version == 2
    assert ctx.store.objects.history(original.id) == [original]
    assert ctx.store.objects.require(original.id).source_refs == ["evt_source"]
