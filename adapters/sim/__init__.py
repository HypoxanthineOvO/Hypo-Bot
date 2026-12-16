import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import httpx
from fastapi import FastAPI
from adapters.kit import AdapterStore
from hypo_agent.brand import profile_path
from hypo_agent.config.loader import expand_env, load_channels, read_yaml, validate
from hypo_agent.core.app import install_errors
from hypo_agent.schema import PresetsResponse
from .service import Simulator
from .routes import register


def create_app(config_dir="config", data_dir="data/sim", core_url="http://127.0.0.1:18420",
               presets_file="adapters/sim/presets.yaml", files_dir=None):
    directory = Path(config_dir).expanduser().resolve()
    channels = load_channels(directory).channels
    external = profile_path(directory).is_file()
    if external:
        channels = [channel for channel in channels if channel.kind == "simulated"]
    path = Path(presets_file)
    preset_data = read_yaml(path)
    if external:
        preset_data = expand_env(preset_data, path.name)
    presets = {channel.id: validate(
        PresetsResponse, preset_data["channels"].get(channel.id, {"places": [], "senders": []}),
        path.name, profile=True)
               for channel in channels}
    store = AdapterStore(data_dir)
    http = httpx.AsyncClient(timeout=3, trust_env=False)
    files_root = Path(files_dir) if files_dir is not None else Path(data_dir).parent / "files"
    files_root.mkdir(parents=True, exist_ok=True)
    simulator = Simulator(channels, store, http, core_url, presets, files_root)

    @asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(simulator.retry_loop())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await simulator.http.aclose()
            store.close()

    app = FastAPI(title="Hypo-Agent 模拟渠道", version="0.1.0", lifespan=lifespan)
    app.state.simulator = simulator
    install_errors(app)
    for channel in channels:
        register(app, simulator, channel)
    return app


def build(ctx):
    return create_app(**ctx)
