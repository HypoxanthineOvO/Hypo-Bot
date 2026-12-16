"""控制台令牌保护的本机管理接口；页面代理不转发 /v1/admin/。"""
import ipaddress
from pathlib import Path
from fastapi import APIRouter, Depends, Request
from hypo_agent.schema import AgentError
from hypo_agent.schema.seed import (SeedRequest, SeedDiffResponse, SeedApplyResponse,
                                    SeedExportResponse, SeedStatusResponse)
from hypo_agent.core.auth import console_auth
from .service import SeedService


def register_seed_admin(app, ctx):
    async def local(request: Request):
        try:
            allowed = request.client and ipaddress.ip_address(request.client.host).is_loopback
        except ValueError:
            allowed = False
        if not allowed:
            raise AgentError("forbidden", "资料管理接口只接受本机连接")

    router = APIRouter(prefix="/v1/admin/seed", dependencies=[Depends(console_auth(ctx)), Depends(local)])

    def service():
        return SeedService(ctx.store, config_version=ctx.config.version,
                           info_class_names=ctx.config.current.gate.info_class_names)

    def target(data_dir):
        if data_dir is not None and Path(data_dir).resolve() != ctx.store.path.resolve():
            raise AgentError("forbidden", "请求的数据目录与运行中的核心不同")

    @router.get("/status", response_model=SeedStatusResponse)
    async def status():
        return SeedStatusResponse(data_dir=str(ctx.store.path.resolve()))

    @router.post("/diff", response_model=SeedDiffResponse)
    async def diff(body: SeedRequest):
        target(body.data_dir)
        return service().diff(body.seed_dir or ctx.config.current.runtime.seed_dir, fill_only=body.fill_only, interview_overrides=body.interview_overrides)

    @router.post("/apply", response_model=SeedApplyResponse)
    async def apply(body: SeedRequest):
        target(body.data_dir)
        return service().apply(body.seed_dir or ctx.config.current.runtime.seed_dir, body.take_file, fill_only=body.fill_only, interview_overrides=body.interview_overrides)

    @router.get("/export", response_model=SeedExportResponse)
    async def export(data_dir: str | None = None):
        target(data_dir)
        return service().export()

    app.include_router(router)
