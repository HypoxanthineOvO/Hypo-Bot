from fastapi import APIRouter, Depends
from hypo_agent.schema import (DebugClockRequest, DebugJudgeRequest,
                               DebugSessionRequest, DebugResponse, AgentError)
from .auth import console_auth


def register_debug(app, ctx):
    async def enabled():
        if not ctx.config.current.runtime.test_hooks:
            raise AgentError("not_found", "接口不存在")

    router = APIRouter(prefix="/v1/debug", dependencies=[Depends(enabled), Depends(console_auth(ctx))])

    @router.post("/clock", response_model=DebugResponse)
    async def clock(body: DebugClockRequest):
        ctx.clock_offset_s += body.advance_s
        return DebugResponse(detail="测试时钟已调整")

    @router.post("/tick", response_model=DebugResponse)
    async def tick():
        await ctx.switchboard.tick()
        await ctx.duty.run_once()
        return DebugResponse(detail="定时检查已执行")

    @router.get("/traces/{trace_id}/pending-effects", include_in_schema=False)
    async def pending_effects(trace_id: str):
        return {"pending": (ctx.behavior.has_pending_receipt(trace_id)
                            or ctx.stickers.has_pending_auto(trace_id))}

    @router.post("/judge", response_model=DebugResponse)
    async def judge(body: DebugJudgeRequest):
        ctx.judge.set_available(body.available)
        return DebugResponse(detail="判断器状态已调整")

    @router.post("/session", response_model=DebugResponse)
    async def session(body: DebugSessionRequest):
        ctx.runtime.set_mode(body.mode)
        return DebugResponse(detail="假会话故障模式已调整")

    app.include_router(router)
