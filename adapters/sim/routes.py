from fastapi import APIRouter, Depends, Request
from hypo_agent.schema import *
from adapters.kit import capabilities as channel_capabilities, health as channel_health
from .models import MemberJoinedRequest


def register(app, simulator, channel):
    async def auth(request: Request):
        if request.headers.get("authorization") != f"Bearer {channel.token}":
            raise AgentError("unauthorized", "模拟渠道令牌不正确")
        if not channel.enabled:
            raise AgentError("unavailable", "模拟渠道未启用")

    router = APIRouter(prefix=f"/{channel.id}", dependencies=[Depends(auth)])

    @router.post("/v1/send", response_model=AdapterSent)
    async def send(body: AdapterSend):
        if channel.seen_from == "owner":
            raise AgentError("forbidden", "本人的号是只读渠道")
        message = simulator.send(channel, body)
        simulator.last_sent[channel.id] = message.at
        if simulator.send_delay_s:
            import asyncio
            await asyncio.sleep(simulator.send_delay_s)
        return AdapterSent(channel_message_id=message.channel_message_id)

    @router.get("/v1/send/{snd_id}", response_model=SendStatus)
    async def status(snd_id: str):
        return simulator.store.status(channel.id, snd_id)

    @router.get("/v1/capabilities", response_model=AdapterCapabilities)
    async def capabilities():
        caps = channel_capabilities(channel, supports_topics=True, reports_members=True)
        return caps.model_copy(update={"can_send_sticker": caps.can_send and channel.supports_stickers is not False})

    @router.get("/v1/health", response_model=Health)
    async def health():
        return channel_health(simulator.store, channel.id)

    @router.post("/v1/simulate", response_model=EventsResponse)
    async def simulate(body: SimulateRequest):
        return await simulator.simulate(channel, body)

    @router.post("/v1/simulate/member_joined", response_model=EventsResponse)
    async def member_joined(body: MemberJoinedRequest):
        return await simulator.member_joined(channel, body)

    @router.get("/v1/simulate/presets", response_model=PresetsResponse)
    async def presets():
        return simulator.presets[channel.id]

    @router.get("/v1/outbox", response_model=OutboxResponse)
    async def outbox():
        return OutboxResponse(messages=simulator.store.outbox(channel.id))

    app.include_router(router)
