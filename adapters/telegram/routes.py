"""Telegram channel endpoints authenticated with the Core channel token."""
import hmac
import logging
from time import monotonic

from fastapi import APIRouter, Body, Depends, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from hypo_agent.schema import (
    HTTP_STATUS, AdapterCapabilities, AdapterSend, AdapterSent, AgentError, Health, SendStatus, TelegramNotifyRequest,
)

from .diagnostics import elapsed_ms, log_id, send_id


log = logging.getLogger(__name__)


class DeliveryRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def observed(request):
            started = monotonic()
            status, error = 500, "internal"
            try:
                response = await handler(request)
                status, error = response.status_code, None
                return response
            except AgentError as exc:
                error = exc.error.code
                status = HTTP_STATUS[error]
                raise
            except RequestValidationError:
                status, error = 400, "RequestValidationError"
                raise
            except Exception as exc:
                error = type(exc).__name__
                raise
            finally:
                log.log(logging.INFO if status < 400 else logging.WARNING,
                        "adapter_receipt route=%s snd_id=%s topic=%s http_status=%s error=%s state=%s "
                        "message_id=%s elapsed_ms=%d", self.path, getattr(request.state, "snd_id", "-"),
                        getattr(request.state, "topic", "-"), status, error, getattr(request.state, "delivery", "-"),
                        getattr(request.state, "message_id", "-"), elapsed_ms(started))
        return observed


async def traced(request, snd_id, topic, action, channel_id, argument):
    request.state.snd_id, request.state.topic = log_id(snd_id), log_id(topic)
    token = send_id.set(request.state.snd_id)
    try:
        log.info("adapter_request route=%s snd_id=%s topic=%s",
                 request.scope["route"].path, request.state.snd_id, request.state.topic)
        receipt = await action(channel_id, argument)
        request.state.delivery = getattr(receipt, "state", "sent")
        request.state.message_id = log_id(receipt.channel_message_id)
        return receipt
    finally:
        send_id.reset(token)


def register(app, adapter, channel):
    async def auth(request: Request):
        given = request.headers.get("authorization", "").encode()
        if not hmac.compare_digest(given, f"Bearer {channel.token}".encode()):
            raise AgentError("unauthorized", "Telegram 适配器令牌不正确")
        if not channel.enabled:
            raise AgentError("unavailable", "Telegram 渠道未启用")

    router = APIRouter(prefix=f"/{channel.id}", dependencies=[Depends(auth)])

    delivery = APIRouter(prefix=f"/{channel.id}", dependencies=[Depends(auth)], route_class=DeliveryRoute)

    @delivery.post("/v1/send", response_model=AdapterSent)
    async def send(request: Request, body: AdapterSend):
        topic = body.place_id.partition(":")[2] or body.topic
        return await traced(request, body.snd_id, topic, adapter.send, channel.id, body)

    @delivery.post("/v1/notify", response_model=AdapterSent, summary="发送、编辑或替换 Telegram 通知")
    async def notify(request: Request, body: TelegramNotifyRequest):
        topic = (body.place_id or "").partition(":")[2] or body.topic
        return await traced(request, body.snd_id, topic, adapter.notify, channel.id, body)

    @delivery.patch("/v1/send/{snd_id}", response_model=AdapterSent, summary="原地更正单条 Telegram 文本")
    async def edit(request: Request, snd_id: str, text: str = Body(embed=True)):
        async def change(channel_id, key):
            return await adapter.change_sent(channel_id, key, text=text)

        return await traced(request, snd_id, None, change, channel.id, snd_id)

    @delivery.delete("/v1/send/{snd_id}", response_model=AdapterSent, summary="撤回单条 Telegram 消息")
    async def withdraw(request: Request, snd_id: str):
        return await traced(request, snd_id, None, adapter.change_sent, channel.id, snd_id)

    @delivery.get("/v1/send/{snd_id}", response_model=SendStatus)
    async def status(request: Request, snd_id: str):
        return await traced(request, snd_id, None, adapter.send_status, channel.id, snd_id)

    @router.get("/v1/capabilities", response_model=AdapterCapabilities)
    async def capabilities():
        return adapter.capabilities(channel.id)

    @router.get("/v1/health", response_model=Health)
    async def health():
        return adapter.health(channel.id)

    app.include_router(delivery)
    app.include_router(router)
