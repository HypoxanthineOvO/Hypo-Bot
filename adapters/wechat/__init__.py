"""Hypo-WeChat 真实微信适配器：只收不发。"""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from adapters.kit import AdapterStore
from adapters.kit.profile import adapter_settings
from hypo_agent.config.loader import load_channels
from hypo_agent.core.app import install_errors
from hypo_agent.shared.partial_send import PARTIAL_SEND_HEADER
from .config import WechatConfig, resolve_send_token, resolve_token, resolve_url
from .routes import register
from .service import PartialSendError, WechatAdapter
from .source import HypoWechatSender, HypoWechatSource, log, quiet_http_logs


def create_app(config_dir="config", data_dir="data/wechat", core_url="http://127.0.0.1:18420",
               wechat_config="config/wechat.yaml", source_transport=None, send_transport=None,
               core_http=None, run_loop=True, env=None):
    quiet_http_logs()
    config = adapter_settings(wechat_config, WechatConfig, config_dir)
    wanted = {b.channel_id for b in config.channels}
    channels = [channel for channel in load_channels(config_dir).channels if channel.id in wanted]
    channel_map = {c.id: c for c in channels}
    store = AdapterStore(data_dir)
    url = resolve_url(config, env)
    token = resolve_token(config, env)
    if not token:
        log.warning("没有找到 Hypo-WeChat 令牌（HYPO_WECHAT_TOKEN_FILE / HYPO_WECHAT_TOKEN / 客户端配置），健康检查将报告不健康")
    source = HypoWechatSource(url, token, config.request_timeout_s, source_transport)
    senders = {}
    for binding in config.channels:
        if binding.allow_send:
            send_token = resolve_send_token(binding)
            if not send_token:
                log.warning("渠道 %s 已配置允许发送，但未能读取独立发送令牌文件，健康检查与发送将受阻", binding.channel_id)
            senders[binding.channel_id] = HypoWechatSender(
                url, send_token, config.request_timeout_s, send_transport
            )
    core_http = core_http or httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=3.0), trust_env=False)
    adapter = WechatAdapter(config, channels, store, source, core_http, core_url, senders=senders,
                            data_dir=Path(data_dir), config_dir=config_dir)

    @asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(adapter.run()) if run_loop else None
        try:
            yield
        finally:
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            for worker in adapter.cloud_workers.values():
                worker.cancel()
            await asyncio.gather(*adapter.cloud_workers.values(), return_exceptions=True)
            await adapter.stop_send_continuations()
            await source.aclose()
            for sender in senders.values():
                await sender.aclose()
            await core_http.aclose()
            store.close()

    app = FastAPI(title="Hypo-Agent 微信适配器", version="0.1.0", lifespan=lifespan)
    app.state.adapter = adapter
    install_errors(app)

    @app.exception_handler(PartialSendError)
    async def partial_send_error(request, exc: PartialSendError):
        return JSONResponse(exc.error.model_dump(exclude_none=True), status_code=409,
                            headers={PARTIAL_SEND_HEADER: exc.details.model_dump_json(exclude_none=True)})

    for channel in channels:
        register(app, adapter, channel)
    return app


def build(ctx):
    return create_app(**ctx)
