"""Generic Hypo-Channel v1 adapter package."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from hypo_agent.schema import AgentError, Error

from .config import ChannelAdapterConfig, ChannelBindingConfig, load_channel_config
from .routes import register
from .service import ChannelAdapter


def create_app(
    config_dir,
    data_dir,
    core_url: str,
    channel_config: str | ChannelAdapterConfig,
    *,
    gateway_transport=None,
    core_transport=None,
    run_loop: bool = True,
    env=None,
) -> FastAPI:
    adapter = ChannelAdapter(
        config_dir=config_dir,
        data_dir=data_dir,
        core_url=core_url,
        channel_config=channel_config,
        gateway_transport=gateway_transport,
        core_transport=core_transport,
        run_loop=run_loop,
        env=env,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await adapter.start()
        try:
            yield
        finally:
            await adapter.aclose()
            adapter.store.close()

    app = FastAPI(title="Hypo-Channel v1 Adapter", lifespan=lifespan)
    app.state.adapter = adapter

    @app.exception_handler(AgentError)
    async def agent_error(_request, exc: AgentError):
        status = {
            "unauthorized": 401,
            "forbidden": 403,
            "not_found": 404,
            "duplicate": 409,
            "invalid_request": 400,
            "timeout": 504,
        }.get(exc.error.code, 503)
        return JSONResponse(status_code=status, content=exc.error.model_dump(exclude_none=True))

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, exc: RequestValidationError):
        return JSONResponse(
            status_code=400,
            content=Error(code="invalid_request", message=f"参数不正确：{exc.errors()[0]['loc']}").model_dump(exclude_none=True),
        )

    for channel in adapter.channels.values():
        register(app, adapter, channel)
    return app


__all__ = [
    "ChannelAdapter",
    "ChannelAdapterConfig",
    "ChannelBindingConfig",
    "create_app",
    "load_channel_config",
]
