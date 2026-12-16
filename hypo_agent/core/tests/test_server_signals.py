import asyncio
import signal
from types import SimpleNamespace
import uvicorn
from hypo_agent.core.server import CoreServer


def test_core_signal_closes_streams_and_second_interrupt_can_force_exit():
    requested = asyncio.Event()
    server = CoreServer(uvicorn.Config(None), requested)
    server.handle_exit(signal.SIGTERM, None)
    assert requested.is_set() and server.should_exit and not server.force_exit
    server.handle_exit(signal.SIGINT, None)
    assert server.force_exit


async def test_programmatic_shutdown_notifies_streams_before_uvicorn(monkeypatch):
    requested = asyncio.Event()
    server = CoreServer(uvicorn.Config(None), requested)
    calls = []
    async def shutdown(self, sockets=None):
        assert requested.is_set()
        calls.append(sockets)
    monkeypatch.setattr(uvicorn.Server, "shutdown", shutdown)
    await server.shutdown(sockets=["listener"])
    assert calls == [["listener"]]


def test_cli_bounds_connection_wait_and_uses_configured_stop_event(monkeypatch, tmp_path):
    from hypo_agent import __main__ as cli
    from hypo_agent.config.runtime import RuntimeConfig

    requested = asyncio.Event()
    runtime = RuntimeConfig(console_token="fixture", timezone="Europe/Paris")
    ctx = SimpleNamespace(config=SimpleNamespace(current=SimpleNamespace(runtime=runtime), version=1),
                          shutdown_requested=requested)
    monkeypatch.setattr(cli, "create_app", lambda *_: SimpleNamespace(state=SimpleNamespace(ctx=ctx)))
    monkeypatch.setattr("sys.argv", ["hypo_agent", "--port", "19420", "--data-dir", str(tmp_path)])
    calls = []

    def setup(data_dir, config, *, timezone):
        assert data_dir == str(tmp_path)
        assert config == runtime.logging and timezone == "Europe/Paris"
        calls.append("setup")

    monkeypatch.setattr(cli, "setup_logging", setup)
    monkeypatch.setattr(cli, "use_runtime_timezone", lambda name: None)
    def server(config, event):
        assert config.timeout_graceful_shutdown == 2
        assert config.host == runtime.host and config.port == 19420 and event is requested
        return SimpleNamespace(run=lambda: calls.append("run"))
    monkeypatch.setattr(cli, "CoreServer", server)
    cli.main()
    assert calls == ["setup", "run"]
