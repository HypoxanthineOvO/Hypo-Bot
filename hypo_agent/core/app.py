import asyncio
import logging
import os
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from hypo_agent.brand import APP_NAME
from hypo_agent.schema import AgentError, Error, HTTP_STATUS
from hypo_agent.issues.routes import register_issues
from .assembly import assemble, worker, duty_loop
from .debug import register_debug
from .http_logging import protect_http_logs
from .loop_watchdog import EventLoopWatchdog


log = logging.getLogger(__name__)


def install_errors(app):
    from .openapi import install_openapi
    install_openapi(app)

    @app.exception_handler(AgentError)
    async def agent_error(request: Request, exc: AgentError):
        return JSONResponse(exc.error.model_dump(exclude_none=True),
                            status_code=HTTP_STATUS[exc.error.code])

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        code = next((code for code, status in HTTP_STATUS.items() if status == exc.status_code), "invalid_request")
        message = "接口不存在" if exc.status_code == 404 else "请求无法处理"
        error = Error(code=code, message=message)
        return JSONResponse(error.model_dump(exclude_none=True), status_code=HTTP_STATUS[code])

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        fields = [".".join(str(p) for p in e["loc"]) for e in exc.errors()]
        error = Error(code="invalid_request", message="参数不正确：" + "、".join(fields))
        return JSONResponse(error.model_dump(exclude_none=True), status_code=400)

    @app.exception_handler(Exception)
    async def internal_error(request: Request, exc: Exception):
        log.error("未处理的核心请求异常", exc_info=exc)
        error = Error(code="internal", message="内部处理失败，请查看系统记录")
        return JSONResponse(error.model_dump(exclude_none=True), status_code=500)


def create_app(config_dir="config", data_dir="data", *, console_dist_dir=None):
    from hypo_agent.comms.routes import register_comms
    from hypo_agent.comms.service import CommsService
    from hypo_agent.voice import register_voice
    from .auth import console_auth

    protect_http_logs()
    ctx = assemble(config_dir, data_dir)
    features = ctx.config.current.features
    if features.comms:
        ctx.comms = CommsService(ctx)
        ctx.modules.append(ctx.comms)

    @asynccontextmanager
    async def lifespan(app):
        tasks = []
        try:
            if os.environ.get("HYPO_CORE_DISABLE_LOOP_WATCHDOG") != "1":
                ctx.loop_watchdog = EventLoopWatchdog(
                    asyncio.get_running_loop(), dump_path=ctx.store.path / "logs" / "loop-stall.log",
                )
                ctx.loop_watchdog.start()
            for module in ctx.modules:
                if hasattr(module, "start"):
                    await module.start()
            await ctx.outbound.reconcile()
            from .startup import record_startup
            record_startup(ctx)
            tasks = [asyncio.create_task(worker(ctx)), asyncio.create_task(duty_loop(ctx)),
                     asyncio.create_task(ctx.config.watch())]
            yield
        finally:
            if ctx.loop_watchdog is not None:
                ctx.loop_watchdog.stop()
            ctx.shutdown_requested.set()
            ctx.stopping.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for module in reversed(ctx.modules):
                if hasattr(module, "stop"):
                    await module.stop()
            await ctx.close_http()
            ctx.store.close()

    app = FastAPI(title=f"{APP_NAME} 核心", version="0.1.0", lifespan=lifespan)
    app.state.ctx = ctx
    app.state.comms = getattr(ctx, "comms", None)
    install_errors(app)

    @app.get("/health", include_in_schema=False)
    async def health():
        return {"ok": True}

    ctx.inbox.register(app)
    ctx.console.register(app)
    register_voice(app, ctx, console_auth(ctx))
    ctx.tools.register(app)
    if features.issues:
        register_issues(app, ctx)
    if features.comms:
        register_comms(app, ctx)
    register_debug(app, ctx)
    from hypo_agent.seed.admin import register_seed_admin
    register_seed_admin(app, ctx)
    from .web import install_console
    install_console(app, ctx, console_dist_dir)
    return app
