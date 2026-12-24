"""Hypo-QQ 双账号适配器。"""
import asyncio
from contextlib import asynccontextmanager
import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from adapters.kit import AdapterStore
from adapters.kit.profile import adapter_settings
from hypo_agent.config.loader import load_channels
from hypo_agent.core.app import install_errors
from hypo_agent.schema.base import HTTP_STATUS
from hypo_agent.shared.partial_send import PARTIAL_SEND_HEADER
from .config import QQConfig, resolve_token, resolve_url
from .routes import register
from .service import QQAdapter
from .sending import ConfirmedNotSent, PartialSendError, QQSender
from .source import HypoQQSendClient, HypoQQSource, log, quiet_http_logs


def create_app(config_dir="config", data_dir="data/qq", core_url="http://127.0.0.1:18420",
               qq_config="config/qq.yaml", source_transport=None, core_http=None,
               run_loop=True, env=None, send_transport=None):
    quiet_http_logs()
    config = adapter_settings(qq_config, QQConfig, config_dir)
    source_url = resolve_url(config, env)
    wanted = {b.channel_id for b in config.channels}
    channels = [channel for channel in load_channels(config_dir).channels if channel.id in wanted]
    roles = {channel.id: channel.seen_from for channel in channels}
    for binding in config.channels:
        binding.check_role(roles.get(binding.channel_id))
    store = AdapterStore(data_dir)
    token = resolve_token(config, env)
    if not token:
        log.warning("没有找到 Hypo-QQ 令牌（HYPO_QQ_TOKEN_FILE / HYPO_QQ_TOKEN / 客户端配置），健康检查将报告不健康")
    source = HypoQQSource(source_url, token, config.request_timeout_s, source_transport)
    core_http = core_http or httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=3.0), trust_env=False)
    adapter = QQAdapter(config, channels, store, source, core_http, core_url, data_dir=data_dir)

    for channel in channels:
        binding = adapter.bindings[channel.id]
        if channel.enabled and binding.allow_send:
            client = HypoQQSendClient(source_url, channel, binding, config.request_timeout_s,
                                      send_transport, read_token=token)
            adapter.senders[channel.id] = QQSender(binding, client, adapter.state, adapter.files_root)

    @asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(adapter.run()) if run_loop else None
        try:
            yield
        finally:
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await adapter.aclose()
            await core_http.aclose()
            store.close()

    app = FastAPI(title="Hypo-Agent QQ 适配器", version="0.1.0", lifespan=lifespan)
    app.state.adapter = adapter
    install_errors(app)

    @app.exception_handler(ConfirmedNotSent)
    async def not_sent(request, exc):
        return JSONResponse(exc.error.model_dump(exclude_none=True), status_code=HTTP_STATUS[exc.error.code],
                            headers={"X-Hypo-Send-Outcome": "not_sent"})

    @app.exception_handler(PartialSendError)
    async def partial_send_error(request, exc):
        return JSONResponse(exc.error.model_dump(exclude_none=True), status_code=409,
                            headers={PARTIAL_SEND_HEADER: exc.details.model_dump_json(exclude_none=True)})

    for channel in channels:
        register(app, adapter, channel)
    return app


def build(ctx):
    return create_app(**ctx)
