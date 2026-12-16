import httpx
import pytest
from adapters.sim import create_app
from hypo_agent.schema import FileRef, SendContent


@pytest.mark.asyncio
async def test_outbound_and_sim_share_file_root_without_core_database_lookup(ctx, make_send, monkeypatch):
    root = ctx.store.path / "files" / "capability"
    root.mkdir()
    (root / "report.txt").write_text("demo")
    ref = FileRef(id="fil_boundary", path="capability/report.txt", name="项目报告.txt",
                  mime="text/plain", size=4, labels=[], origin="cap_test")
    ctx.store.files.put(ref)
    monkeypatch.setattr(ctx.gate, "resolve_topic", lambda request, route: "projects", raising=False)
    for channel in ctx.config.current.channels.channels:
        channel.endpoint = "http://sim/" + channel.id
    app = create_app(data_dir=ctx.store.path / "sim")
    sim = app.state.simulator
    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sim")
    try:
        result = await ctx.outbound.send(make_send(content=[SendContent(type="text", text="附上报告"),
                                        SendContent(type="file", file_id=ref.id)]))
        assert result.status == "sent"
        messages = sim.store.outbox("sim_qq")
        assert len(messages) == 1 and messages[0].topic == "projects"
        file = messages[0].content[1]
        assert file.path == ref.path and file.name == ref.name
        assert file.mime == ref.mime and file.size == 4
        assert sim.files_root.resolve() == (ctx.store.path / "files").resolve()
        assert sim.store.db.execute("SELECT name FROM sqlite_master WHERE name='files'").fetchone() is None
    finally:
        await sim.http.aclose()
        sim.store.close()
