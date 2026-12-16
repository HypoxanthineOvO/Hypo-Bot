import pytest
from hypo_agent.schema import AgentError, RawContent
from test_inbox import raw


def attach(ctx, tmp_path, key="sim_qq:file"):
    directory = ctx.store.path / "files" / "sim_qq"
    directory.mkdir(exist_ok=True)
    (directory / "report.txt").write_text("demo")
    event = raw(ctx, key)
    event.content = [RawContent(type="file", path="sim_qq/report.txt", name="报告.txt",
                               mime="text/plain", size=4)]
    return event


@pytest.mark.asyncio
async def test_attachment_registration_and_duplicate_confirmation(ctx, tmp_path):
    incoming = attach(ctx, tmp_path)
    event = (await ctx.inbox.accept("sim_qq", [incoming]))[0]
    ref = ctx.store.files.require(event.content[0].file_id)
    assert ref.path == "sim_qq/report.txt" and ref.name == "报告.txt"
    assert ref.origin == event.id and ref.size == 4
    assert (await ctx.inbox.accept("sim_qq", [incoming]))[0] == event
    assert len(ctx.store.files.list()) == 1
    changed = incoming.model_copy(deep=True)
    changed.content[0].name = "另一个名称.txt"
    with pytest.raises(AgentError) as error:
        await ctx.inbox.accept("sim_qq", [changed])
    assert error.value.error.code == "duplicate"


@pytest.mark.asyncio
async def test_attachment_and_batch_roll_back_together(ctx, tmp_path, monkeypatch):
    incoming = attach(ctx, tmp_path)
    def fail(event):
        assert len(ctx.store.files.list()) == 1
        raise RuntimeError("归批中断")
    monkeypatch.setattr(ctx.switchboard, "assign", fail)
    with pytest.raises(RuntimeError):
        await ctx.inbox.accept("sim_qq", [incoming])
    assert ctx.store.files.list() == []
    assert ctx.store.events.list() == []
    assert ctx.store.db.execute("SELECT COUNT(*) FROM meta WHERE key LIKE 'inbox_raw:%'").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_attachment_cannot_escape_own_directory(ctx, tmp_path):
    incoming = attach(ctx, tmp_path)
    incoming.content[0].path = "sim_tg/report.txt"
    with pytest.raises(AgentError) as error:
        await ctx.inbox.accept("sim_qq", [incoming])
    assert error.value.error.code == "forbidden"
    incoming.content[0].path = "sim_qq/outside.txt"
    (ctx.store.path / "files" / "sim_qq" / "outside.txt").symlink_to(tmp_path / "outside.txt")
    with pytest.raises(AgentError) as error:
        await ctx.inbox.accept("sim_qq", [incoming])
    assert error.value.error.code == "forbidden"
