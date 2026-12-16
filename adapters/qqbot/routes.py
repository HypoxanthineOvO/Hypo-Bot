"""Channel HTTP contract and QQ-local aliases for media send parts."""
import hmac
from typing import Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import field_validator

from hypo_agent.schema import AdapterCapabilities, AdapterContent, AdapterSend, AdapterSent, AgentError
from hypo_agent.schema import HTTP_STATUS, Health, SendStatus

from .service import ConfirmedOutcome


class QQBotContent(AdapterContent):
    type: Literal["text", "file", "image", "audio", "voice", "video"]

    @field_validator("path")
    @classmethod
    def relative_attachment_path(cls, value):
        # The service checks URLs and confines local paths to core_files_dir.
        return value


class QQBotSend(AdapterSend):
    content: list[QQBotContent]


def register(app, adapter, channel):
    async def auth(request: Request):
        given = request.headers.get("authorization", "").encode()
        if not channel.token or not hmac.compare_digest(given, f"Bearer {channel.token}".encode()):
            raise AgentError("unauthorized", "QQ Bot 适配器令牌不正确")

    router = APIRouter(prefix=f"/{channel.id}", dependencies=[Depends(auth)])

    @router.post("/v1/send", response_model=AdapterSent)
    async def send(body: QQBotSend):
        try:
            return await adapter.send(body)
        except ConfirmedOutcome as exc:
            return JSONResponse(status_code=HTTP_STATUS[exc.error.code],
                                content=exc.error.model_dump(exclude_none=True),
                                headers={"X-Hypo-Send-Outcome": "not_sent"})

    @router.get("/v1/send/{snd_id}", response_model=SendStatus)
    async def status(snd_id: str):
        return await adapter.send_status(snd_id)

    @router.get("/v1/send/{snd_id}/detail")
    async def send_detail(snd_id: str):
        return adapter.send_detail(snd_id)

    @router.delete("/v1/send/{snd_id}")
    async def recall(snd_id: str):
        return await adapter.recall(snd_id)

    @router.get("/v1/status")
    async def account_status():
        return await adapter.account_status()

    @router.get("/v1/groups/{group_openid}/status")
    async def group_status(group_openid: str):
        return await adapter.group_status(group_openid)

    @router.get("/v1/users/{user_openid}/info")
    async def user_info(user_openid: str):
        return await adapter.user_info(user_openid)

    @router.get("/v1/capabilities", response_model=AdapterCapabilities)
    async def capabilities():
        return adapter.capabilities()

    @router.get("/v1/health", response_model=Health)
    async def health():
        return adapter.health()

    @router.get("/v1/health/detail")
    async def health_detail():
        return adapter.health_detail()

    app.include_router(router)
