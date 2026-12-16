import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest

from adapters.qqbot.config import DEFAULT_INTENTS
from adapters.qqbot.gateway import QQBotGateway

from .conftest import ACCESS


async def test_gateway_dispatches_group_lifecycle_events():
    received = []

    async def dispatch(event, data, bot_id):
        received.append((event, data, bot_id))

    gateway = QQBotGateway(None, DEFAULT_INTENTS, dispatch)
    gateway.bot_id = "bot-a"
    data = {"group_openid": "group-a"}
    await gateway._dispatch({"t": "GROUP_ADD_ROBOT", "d": data, "s": 1})
    await gateway._dispatch({"t": "GROUP_DEL_ROBOT", "d": data, "s": 2})
    assert received == [("GROUP_ADD_ROBOT", data, "bot-a"), ("GROUP_DEL_ROBOT", data, "bot-a")]
    assert gateway.sequence == 2


class FakeSocket:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.outgoing = asyncio.Queue()

    async def recv(self):
        return json.dumps(await self.incoming.get())

    async def send(self, data):
        await self.outgoing.put(json.loads(data))

    def deliver(self, op, data=None, **fields):
        self.incoming.put_nowait({"op": op, "d": data, **fields})

    async def outbound(self):
        return await asyncio.wait_for(self.outgoing.get(), 2)


async def test_gateway_identify_heartbeat_resume_and_invalid_session(application, group_message, caplog):
    def handler(request):
        assert request.url.path == "/gateway"
        return httpx.Response(200, json={"url": "wss://gateway.example/ws"})

    async with application(handler) as (_, adapter, _):
        sockets = [FakeSocket() for _ in range(3)]
        options = []

        @asynccontextmanager
        async def connector(url, **kwargs):
            assert url == "wss://gateway.example/ws"
            options.append(kwargs)
            yield sockets[len(options) - 1]

        gateway = QQBotGateway(adapter.client, DEFAULT_INTENTS, adapter.dispatch, connector=connector)
        first, second, third = sockets
        async with asyncio.timeout(5):
            first.deliver(10, {"heartbeat_interval": 40})
            task = asyncio.create_task(gateway.run_session())
            identify = await first.outbound()
            assert identify["op"] == 2
            assert identify["d"]["token"] == f"QQBot {ACCESS}"
            assert identify["d"]["intents"] == DEFAULT_INTENTS
            assert options[0]["proxy"] is None and options[0]["logger"].disabled

            first.deliver(0, {"session_id": "session-a", "user": {"id": "bot-a"}}, t="READY", s=8)
            first.deliver(0, group_message, t="GROUP_AT_MESSAGE_CREATE", s=9)
            assert await first.outbound() == {"op": 1, "d": 9}
            first.deliver(11)
            assert await first.outbound() == {"op": 1, "d": 9}
            assert gateway.ready
            first.deliver(11)
            first.deliver(7)
            await task

            second.deliver(10, {"heartbeat_interval": 1000})
            task = asyncio.create_task(gateway.run_session())
            assert await second.outbound() == {
                "op": 6, "d": {"token": f"QQBot {ACCESS}", "session_id": "session-a", "seq": 9},
            }
            second.deliver(0, {}, t="RESUMED", s=10)
            second.deliver(0, group_message, t="GROUP_MESSAGE_CREATE", s=11)
            second.deliver(9, False)
            await task
            assert gateway.sequence is None
            assert len(adapter.store.pending("qq")) == 1

            third.deliver(10, {"heartbeat_interval": 1000})
            task = asyncio.create_task(gateway.run_session())
            assert (await third.outbound())["op"] == 2
            third.deliver(7)
            await task
    assert ACCESS not in caplog.text


async def test_restart_resumes_only_processed_sequence_then_invalid_session_clears(application, group_message):
    def handler(request):
        return httpx.Response(200, json={"url": "wss://gateway.example/ws"})

    async with application(handler) as (_, adapter, _):
        gateway = adapter.gateway
        await gateway._dispatch({"t": "READY", "d": {"session_id": "s", "user": {"id": "bot"}}, "s": 6})
        await gateway._dispatch({"t": "GROUP_MESSAGE_CREATE", "d": group_message, "s": 7})

        async def interrupted(*args):
            raise OSError

        gateway.dispatch = interrupted
        with pytest.raises(OSError):
            await gateway._dispatch({"t": "GROUP_MESSAGE_CREATE", "d": group_message, "s": 8})

    async with application(handler) as (_, adapter, _):
        socket = FakeSocket()

        @asynccontextmanager
        async def connector(*args, **kwargs):
            yield socket

        adapter.gateway.connector = connector
        assert adapter.gateway.bot_id == "bot"
        socket.deliver(10, {"heartbeat_interval": 1000})
        socket.deliver(9, False)
        await adapter.gateway.run_session()
        request = await socket.outbound()
        assert request["op"] == 6 and request["d"]["seq"] == 7 and request["d"]["session_id"] == "s"
    async with application(handler) as (_, adapter, _):
        assert adapter.gateway.session_id is adapter.gateway.sequence is None
