from fastapi import Request
from hypo_agent.schema import AgentError


def bearer(request: Request) -> str:
    value = request.headers.get("authorization", "")
    if not value.startswith("Bearer "):
        raise AgentError("unauthorized", "需要本机接口令牌")
    return value[7:]


def console_auth(ctx):
    async def verify(request: Request):
        if request.scope.get("hypo.local_console") is True:
            return
        token = ctx.config.current.runtime.console_token
        if not token or bearer(request) != token:
            raise AgentError("unauthorized", "控制台令牌不正确")
    return verify


def channel_auth(ctx):
    async def verify(request: Request, channel_id: str):
        channel = next((c for c in ctx.config.current.channels.channels
                        if c.id == channel_id and c.enabled), None)
        if not channel or bearer(request) != channel.token:
            raise AgentError("unauthorized", "渠道未启用或令牌不正确")
    return verify
