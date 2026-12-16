"""Reconnectable QQ Bot Gateway WebSocket session."""
import asyncio
import json
import logging
import math
import sqlite3
import time

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, WebSocketException

from .client import QQBotError
from .mapping import INBOUND_EVENTS, LIFECYCLE_EVENTS

log = logging.getLogger(__name__)
# Library DEBUG logs frame bodies, including Identify and Resume credentials.
wire_log = logging.getLogger(__name__ + ".wire")
wire_log.addHandler(logging.NullHandler())
wire_log.propagate = False
wire_log.disabled = True

RESET_SESSION_CLOSES = {4006, 4007, *range(4900, 4914)}
FATAL_CLOSES = {4001, 4002, 4010, 4011, 4012, 4013, 4014, 4914, 4915}


class GatewayProtocolError(Exception):
    pass


class QQBotGateway:
    def __init__(self, client, intents, dispatch, *, connector=connect, ledger=None):
        self.client, self.intents, self.dispatch, self.connector = client, intents, dispatch, connector
        self.session_id = None
        self.sequence = None
        self.bot_id = ""
        self.ready = False
        self.last_error = None
        self.ledger = ledger
        if ledger and (saved := ledger.gateway()):
            self.session_id, self.sequence, self.bot_id = saved

    async def run(self):
        delay = 1
        while True:
            started = time.monotonic()
            minimum_delay = 1
            try:
                await self.run_session()
            except ConnectionClosed as exc:
                code = exc.rcvd.code if exc.rcvd else None
                self.last_error = "gateway_closed"
                if code == 4004:
                    self.client.invalidate_token()
                if code in RESET_SESSION_CLOSES:
                    self._reset()
                if code in FATAL_CLOSES:
                    self.last_error = "gateway_fatal_close"
                    log.warning("QQ Bot 网关关闭，需要检查平台配置（关闭码 %s）", code)
                    return
                if code == 4008:
                    minimum_delay = 60
            except QQBotError as exc:
                self.last_error = exc.key
            except (GatewayProtocolError, OSError, ValueError, WebSocketException, sqlite3.Error):
                self.last_error = "gateway_unavailable"
            if time.monotonic() - started >= 60:
                delay = 1
            if self.last_error:
                log.warning("QQ Bot 网关连接中断（%s）", self.last_error)
            await asyncio.sleep(max(delay, minimum_delay))
            delay = min(delay * 2, 60)

    def _reset(self):
        if self.ledger:
            self.ledger.save_gateway(None, None, "")
        self.session_id = self.sequence = None
        self.bot_id = ""

    @staticmethod
    async def _send(ws, op, data):
        await ws.send(json.dumps({"op": op, "d": data}))

    @staticmethod
    async def _read(ws):
        try:
            data = json.loads(await ws.recv())
        except (ValueError, UnicodeError):
            raise GatewayProtocolError from None
        if not isinstance(data, dict):
            raise GatewayProtocolError
        return data

    async def run_session(self):
        self.ready = False
        self.last_error = None
        url = await self.client.get_gateway()
        if not url.startswith("wss://"):
            raise GatewayProtocolError
        async with self.connector(url, proxy=None, open_timeout=20, close_timeout=5,
                                  ping_interval=None, logger=wire_log) as ws:
            hello = await asyncio.wait_for(self._read(ws), timeout=20)
            data = hello.get("d")
            interval = data.get("heartbeat_interval") if isinstance(data, dict) else None
            if (hello.get("op") != 10 or type(interval) not in (int, float)
                    or not 0 < interval <= 600_000 or not math.isfinite(interval)):
                raise GatewayProtocolError
            token = f"QQBot {await self.client.access_token()}"
            if self.session_id and self.sequence is not None:
                await self._send(ws, 6, {"token": token, "session_id": self.session_id, "seq": self.sequence})
            else:
                await self._send(ws, 2, {"token": token, "intents": self.intents, "shard": [0, 1],
                                       "properties": {"$browser": "Hypo-Agent", "$device": "Hypo-Agent"}})
            try:
                await self._session_tasks(ws, interval / 1000 * 0.8)
            finally:
                self.ready = False

    async def _session_tasks(self, ws, interval):
        queue = asyncio.Queue(maxsize=128)
        ack = asyncio.Event()
        ack.set()

        async def heartbeat():
            while True:
                await asyncio.sleep(interval)
                if not ack.is_set():
                    raise GatewayProtocolError
                ack.clear()
                await self._send(ws, 1, self.sequence)

        async def receive():
            while True:
                payload = await self._read(ws)
                op = payload.get("op")
                if op == 0:
                    try:
                        queue.put_nowait(payload)
                    except asyncio.QueueFull:
                        raise GatewayProtocolError from None
                elif op == 1:
                    await self._send(ws, 1, self.sequence)
                elif op == 11:
                    ack.set()
                elif op == 7 or op == 9:
                    try:
                        await queue.join()
                    finally:
                        if op == 9 and payload.get("d") is not True:
                            self._reset()
                    return

        async def process():
            while True:
                payload = await queue.get()
                try:
                    await self._dispatch(payload)
                finally:
                    queue.task_done()

        tasks = [asyncio.create_task(coroutine()) for coroutine in (receive, process, heartbeat)]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _dispatch(self, payload):
        event, data = payload.get("t"), payload.get("d")
        if event == "READY" and isinstance(data, dict):
            session_id = data.get("session_id")
            if not isinstance(session_id, str) or not session_id:
                raise GatewayProtocolError
            self.sequence = None
            self.session_id = session_id
            user = data.get("user")
            bot_id = user.get("id") if isinstance(user, dict) else None
            self.bot_id = bot_id if isinstance(bot_id, str) else ""
            self.ready = True
        elif event == "RESUMED":
            self.ready = True
        elif isinstance(event, str) and event in (INBOUND_EVENTS | LIFECYCLE_EVENTS) and isinstance(data, dict):
            await self.dispatch(event, data, self.bot_id)
        seq = payload.get("s")
        if type(seq) is int and (self.sequence is None or seq > self.sequence):
            if self.ledger and self.session_id:
                self.ledger.save_gateway(self.session_id, seq, self.bot_id)
            self.sequence = seq
