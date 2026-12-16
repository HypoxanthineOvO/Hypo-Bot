"""Standalone Tencent Official QQ Bot v2 adapter."""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI

from adapters.kit import AdapterStore
from hypo_agent.core.app import install_errors
from hypo_agent.core.http_logging import protect_http_logs

from .client import API_BASE, TOKEN_URL, QQBotClient
from .config import load_config, load_credentials
from .gateway import QQBotGateway, wire_log
from .routes import register
from .service import QQBotService


def create_app(config_dir="config", data_dir="data/qqbot", core_url="http://127.0.0.1:18420",
               qqbot_config=None, *, source_transport=None, core_http=None, run_loop=True,
               api_base=API_BASE, token_url=TOKEN_URL, files_dir=None):
    config_dir = Path(config_dir).expanduser()
    config_path = Path(qqbot_config).expanduser() if qqbot_config is not None else config_dir / "qqbot.yaml"
    config, channel = load_config(config_path, config_dir)
    if files_dir is not None and "core_files_dir" not in config.model_fields_set:
        config.core_files_dir = Path(files_dir)
    protect_http_logs()
    # 外层日志配置可能恢复禁用的 logger，网关原始帧始终静默。
    wire_log.disabled = True
    credentials = load_credentials(config.channels[0], config_path) if channel.enabled else None
    store = AdapterStore(data_dir)
    client = (QQBotClient(*credentials, api_base=api_base, token_url=token_url, transport=source_transport)
              if credentials else None)
    if core_http is None:
        core_http = httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=3.0), trust_env=False)
    adapter = QQBotService(config, channel, store, client, core_http, core_url)
    # 保持推送健康状态，QQ Bot 的轮询只在错误状态变化时记日志。
    adapter.pusher.report_cooldown = True
    if client:
        adapter.gateway = QQBotGateway(client, config.intents, adapter.dispatch, ledger=adapter.ledger)

    @asynccontextmanager
    async def lifespan(app):
        tasks = []
        if run_loop and adapter.gateway:
            tasks = [
                asyncio.create_task(adapter.gateway.run()),
                asyncio.create_task(adapter.run_pusher()),
                asyncio.create_task(client.run_token_refresh()),
            ]
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                await core_http.aclose()
            finally:
                try:
                    if client:
                        await client.aclose()
                finally:
                    store.close()

    app = FastAPI(title="Hypo-Agent QQ Bot 适配器", version="0.1.0", lifespan=lifespan)
    app.state.adapter = adapter
    install_errors(app)
    register(app, adapter, channel)
    return app


def build(ctx):
    return create_app(**ctx)
