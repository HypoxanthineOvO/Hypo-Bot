"""Bidirectional Telegram Bot API adapter."""
import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path

from fastapi import FastAPI
import httpx
import yaml

from .client import TelegramBotClient, TelegramError, message_chunks
from .config import load_config, load_env_file


def _console_token(config_dir):
    if token := os.environ.get("HYPO_CONSOLE_TOKEN"):
        return token.strip()
    token_file = Path(os.environ.get("HYPO_CONSOLE_TOKEN_FILE") or Path(config_dir) / "console_token")
    try:
        return token_file.expanduser().read_text().strip()
    except (OSError, UnicodeError):
        pass
    try:
        runtime = yaml.safe_load((Path(config_dir) / "runtime.yaml").read_text()) or {}
    except (OSError, UnicodeError, yaml.YAMLError):
        return None
    token = runtime.get("console_token") if isinstance(runtime, dict) else None
    return token.strip() if isinstance(token, str) else None


def create_app(config_dir="config", data_dir="data/telegram", core_url="http://127.0.0.1:18420",
               telegram_config="config/telegram.yaml", source_transport=None, core_http=None, run_loop=True,
               works_transport=None, works_undo_transport=None):
    from adapters.kit import AdapterStore
    from hypo_agent.config.loader import load_channels
    from hypo_agent.core.app import install_errors
    from .routes import register
    from .service import TelegramAdapter

    config = load_config(telegram_config)
    available = {channel.id: channel for channel in load_channels(config_dir).channels}
    channels = []
    settings = {}
    for binding in config.channels:
        channel = available.get(binding.channel_id)
        if channel is None:
            raise ValueError(f"channels.yaml 里没有 {binding.channel_id}")
        channels.append(channel)
        if channel.enabled:
            try:
                env = load_env_file(binding.token_env_file)
            except (OSError, ValueError):
                raise ValueError("无法读取 Telegram Bot 令牌文件") from None
            settings[channel.id] = (env.get("TELEGRAM_BOT_TOKEN"), binding.proxy_url or env.get("TELEGRAM_PROXY_URL"))

    clients = {key: TelegramBotClient(token, proxy, transport=source_transport)
               for key, (token, proxy) in settings.items()}
    store = AdapterStore(data_dir)
    core_http = core_http or httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=3.0), trust_env=False)
    archive_enabled = any(binding.channel_id in clients and binding.agenda and binding.agenda.enabled
                          and binding.agenda.core_archive_enabled for binding in config.channels)
    issues_enabled = any(binding.channel_id in clients and binding.issues_board and binding.issues_board.enabled
                         for binding in config.channels)
    adapter = TelegramAdapter(config, channels, store, clients, core_http, core_url,
        agenda_db=Path(data_dir) / "agenda.db", works_transport=works_transport,
        works_undo_transport=works_undo_transport,
        console_token=_console_token(config_dir) if archive_enabled or issues_enabled else None)

    @asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(adapter.run_forever()) if run_loop else None
        try:
            yield
        finally:
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await adapter.close_agendas()
            await asyncio.gather(*(client.aclose() for client in clients.values()))
            await core_http.aclose()
            store.close()

    app = FastAPI(title="Hypo-Agent Telegram 适配器", version="0.1.0", lifespan=lifespan)
    app.state.adapter = adapter
    install_errors(app)
    for channel in channels:
        register(app, adapter, channel)
    return app


def build(ctx):
    return create_app(**ctx)


__all__ = ["TelegramBotClient", "TelegramError", "message_chunks", "load_config", "load_env_file", "create_app", "build"]
