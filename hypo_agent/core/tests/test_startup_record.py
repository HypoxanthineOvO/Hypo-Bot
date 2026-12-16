import pytest
from hypo_agent.core import create_app
from hypo_agent.schema import SYSTEM_MODULE_ID, SYSTEM_MODULE_NAME


@pytest.mark.asyncio
async def test_first_start_and_restart_write_system_records(tmp_path, adapter_mock, demo_config):
    expected = ["核心程序首次启动", "核心程序已启动，接着处理上次没做完的事"]
    for index, summary in enumerate(expected, start=1):
        app = create_app(demo_config, tmp_path / "data")
        await app.state.ctx.http.aclose()
        app.state.ctx.http = adapter_mock.client()
        async with app.router.lifespan_context(app):
            records = [entry for entry in app.state.ctx.store.journal.list(trace_id="system")
                       if entry.module == SYSTEM_MODULE_ID and entry.action == "accept"]
            assert len(records) == index
            assert records[-1].summary == summary
            assert records[-1].module == SYSTEM_MODULE_ID == "core"
            assert SYSTEM_MODULE_NAME == "核心程序"
            assert app.state.ctx.store.db.execute("SELECT value FROM meta WHERE key='core_started'").fetchone()
