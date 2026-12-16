"""Hypo-QQ 真实QQ 适配器：只收不发。"""
import asyncio
from contextlib import asynccontextmanager
import httpx
from fastapi import FastAPI
from adapters.kit import AdapterStore
from adapters.kit.profile import adapter_settings
from hypo_agent.config.loader import load_channels
from hypo_agent.core.app import install_errors
from .config import QQConfig, resolve_token, resolve_url
from .routes import register
from .service import QQAdapter
from .source import HypoQQSource, log, quiet_http_logs


def create_app(config_dir="config", data_dir="data/qq", core_url="http://127.0.0.1:18420",
               qq_config="config/qq.yaml", source_transport=None, core_http=None,
               run_loop=True, env=None):
    quiet_http_logs()
    config = adapter_settings(qq_config, QQConfig, config_dir)
    source_url = resolve_url(config, env)
    wanted = {b.channel_id for b in config.channels}
    channels = [channel for channel in load_channels(config_dir).channels if channel.id in wanted]
    store = AdapterStore(data_dir)
    token = resolve_token(config, env)
    if not token:
        log.warning("没有找到 Hypo-QQ 令牌（HYPO_QQ_TOKEN_FILE / HYPO_QQ_TOKEN / 客户端配置），健康检查将报告不健康")
    source = HypoQQSource(source_url, token, config.request_timeout_s, source_transport)
    core_http = core_http or httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=3.0), trust_env=False)
    adapter = QQAdapter(config, channels, store, source, core_http, core_url, data_dir=data_dir)

    @asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(adapter.run()) if run_loop else None
        try:
            yield
        finally:
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await source.aclose()
            await core_http.aclose()
            store.close()

    app = FastAPI(title="Hypo-Agent QQ 适配器（只读）", version="0.1.0", lifespan=lifespan)
    app.state.adapter = adapter
    install_errors(app)
    for channel in channels:
        register(app, adapter, channel)
    return app


def build(ctx):
    return create_app(**ctx)
