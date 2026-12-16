"""Owner voice API over the normal, durable inbox and outbound pipeline."""
import asyncio
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import Field, StringConstraints

from hypo_agent.schema import AgentError, Event, Model, SendRequest
from hypo_agent.store.privacy import replace_accounts
from hypo_agent.voice_turn import is_voice_turn, terminal_at

WAKE_FALLBACK_S = .05
HEARTBEAT_S = 15
SSE_ORDER = {"": 0, "accepted": 1, "reply": 2, "failed": 2, "done": 3}

# The A4 receipt and the actual destination are written with the send status. The
# journal archiver preserves the A4 timestamp in meta before removing old rows.
# Strip s.id's column affinity so SQLite searches the JSON expression index.
REPLIES_SQL = """SELECT s.data, coalesce((
        SELECT json_extract(j.data,'$.at') FROM journal j
        WHERE json_extract(j.data,'$.refs.snd_id') = +s.id
          AND json_extract(j.data,'$.module') = 'A4'
          AND json_extract(j.data,'$.action') = 'send'
          AND json_extract(j.data,'$.outcome') = 'ok'
          AND json_extract(j.data,'$.detail.status') = 'sent'
          AND json_extract(j.data,'$.detail.phase') IN ('result', 'query_result')
        ORDER BY j.rowid LIMIT 1
    ), archived.value) AS sent_at
    FROM sends s
    JOIN meta route ON route.key = 'send_route:' || s.id
    LEFT JOIN meta archived ON archived.key = 'send_time_a4:' || s.id
    WHERE json_extract(s.data,'$.trace_id') = ? AND route.value = ?
      AND json_extract(s.data,'$.status') = 'sent'
      AND json_extract(s.data,'$.kind') = 'say'
      AND json_extract(s.data,'$.target.place') = route.value
      AND json_extract(s.data,'$.verdict.decision') = 'allow'
      AND json_extract(s.data,'$.origin_snd_id') IS NULL
      AND s.id NOT GLOB 'snd_ack_*' AND s.id NOT GLOB 'snd_commentary_*'
    ORDER BY julianday(sent_at), s.rowid"""


class VoiceTurnRequest(Model):
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]
    request_id: UUID | None = None
    device_id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
    conversation_hint: str | None = Field(default=None, max_length=256)


class VoiceTurnIds(Model):
    turn_id: str
    evt_id: str
    bat_id: str
    request_id: UUID


class VoiceTurnAccepted(VoiceTurnIds):
    status: Literal["accepted"] = "accepted"


class VoiceTurnSnapshot(VoiceTurnIds):
    status: Literal["accepted", "running", "replied", "failed"]
    elapsed_ms: int
    snd_id: str | None = None
    text: str | None = None
    error: Literal["turn_failed", "no_reply"] | None = None


def identifiers(event):
    return {"turn_id": event.id, "evt_id": event.id, "bat_id": event.bat_id,
            "request_id": event.payload["request_id"]}


def require_turn(ctx, turn_id):
    event = ctx.store.events.get(turn_id)
    if event is None or not is_voice_turn(event):
        raise AgentError("not_found", "语音请求不存在")
    return event


def first_reply(ctx, event, place):
    rows = ctx.store.db.execute(REPLIES_SQL, (event.bat_id, place)).fetchall()
    for raw, sent_at in rows:
        if sent_at is None:
            continue
        send = SendRequest.model_validate_json(raw)
        if not send.dlv_id or any(part.type != "text" or part.file_id for part in send.content):
            continue
        text = "\n".join(part.text.strip() for part in send.content if part.text and part.text.strip())
        delivery = ctx.store.deliveries.get(send.dlv_id)
        if (not text or not delivery or delivery.origin_dlv_id or delivery.expect != "reply"
                or send.from_node != delivery.node_id or delivery.trace_id != event.bat_id
                or delivery.reply_place != place
                or [item.id for item in delivery.events] != [event.id]):
            continue
        names = ctx.store.account_names(event.bat_id)
        return send.id, replace_accounts(text, names), datetime.fromisoformat(sent_at)
    return None


def snapshot(ctx, event):
    batch = ctx.store.batches.require(event.bat_id)
    fields = identifiers(event)
    at = ctx.now()
    if reply := first_reply(ctx, event, batch.place_key):
        snd_id, text, at = reply
        fields.update(status="replied", snd_id=snd_id, text=text)
    elif batch.status in ("done", "failed"):
        at = terminal_at(ctx, batch)
        fields.update(status="failed", error="turn_failed" if batch.status == "failed" else "no_reply")
    else:
        fields.update(status="accepted" if batch.status == "closed" and batch.stage is None else "running")
    return VoiceTurnSnapshot(**fields,
        elapsed_ms=max(0, int((at - event.received_at).total_seconds() * 1000)))


async def read_committed(ctx, query, arg):
    # The writer connection is shared. If a coroutine has yielded during a
    # transaction, read from a separate snapshot so SSE never emits rolled-back data.
    if ctx.store.depth:
        return await ctx.console.read(query, arg)
    return query(ctx, arg)


def frame(kind, data):
    return f"id: {kind}\nevent: {kind}\ndata: {data.model_dump_json()}\n\n"


async def turn_events(ctx, request, event: Event, cursor: int):
    if cursor == SSE_ORDER["done"]:
        return
    waiter = asyncio.Event()
    waiters = ctx.voice_waiters.setdefault(event.bat_id, set())
    waiters.add(waiter)
    loop = asyncio.get_running_loop()
    heartbeat = loop.time() + HEARTBEAT_S
    try:
        if cursor < SSE_ORDER["accepted"]:
            yield frame("accepted", VoiceTurnSnapshot(**identifiers(event), status="accepted", elapsed_ms=0))
        while (not ctx.shutdown_requested.is_set() and not ctx.stopping.is_set()
               and not await request.is_disconnected()):
            waiter.clear()
            current = await read_committed(ctx, snapshot, event)
            if current.status in ("replied", "failed"):
                kind = "reply" if current.status == "replied" else "failed"
                if cursor < SSE_ORDER[kind]:
                    yield frame(kind, current)
                yield frame("done", current)
                return
            if loop.time() >= heartbeat:
                yield ": heartbeat\n\n"
                heartbeat = loop.time() + HEARTBEAT_S
            try:
                await asyncio.wait_for(waiter.wait(), WAKE_FALLBACK_S)
            except TimeoutError:
                pass
    finally:
        waiters.remove(waiter)
        if not waiters:
            ctx.voice_waiters.pop(event.bat_id)


def register_voice(app, ctx, auth):
    router = APIRouter(prefix="/v1/voice/turns", tags=["voice"],
                       dependencies=[Depends(auth)])

    @router.post("", response_model=VoiceTurnAccepted)
    async def create_turn(body: VoiceTurnRequest):
        event = await ctx.inbox.accept_voice_turn(
            body.text, str(body.request_id or uuid4()), body.device_id, body.conversation_hint)
        return VoiceTurnAccepted(**identifiers(event))

    @router.get("/{turn_id}", response_model=VoiceTurnSnapshot)
    async def get_turn(turn_id: str):
        event = await read_committed(ctx, require_turn, turn_id)
        return await read_committed(ctx, snapshot, event)

    @router.get("/{turn_id}/events", response_class=StreamingResponse, responses={200: {
        "description": "事件顺序为 accepted、reply 或 failed、done。事件 data 与 GET 快照使用同一模型。"
                       "用 Last-Event-ID 续读，事件 ID 为该语音回合内的事件名。",
        "content": {"text/event-stream": {"schema": {"$ref": "#/components/schemas/VoiceTurnSnapshot"}}},
    }})
    async def events(request: Request, turn_id: str):
        event = await read_committed(ctx, require_turn, turn_id)
        cursor = request.headers.get("last-event-id", "")
        if cursor not in SSE_ORDER:
            raise AgentError("invalid_request", "语音事件续读位置不正确")
        return StreamingResponse(turn_events(ctx, request, event, SSE_ORDER[cursor]),
            media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    app.include_router(router)
