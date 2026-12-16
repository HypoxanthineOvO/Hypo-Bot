"""按真实 Hypo-QQ API 形状做的本地假服务（只覆盖适配器用到的接口和写接口的桩）。

这里模拟 Hypo-QQ 的本地读取接口：
- GET /v1/health -> {status, accounts: {id: {state, tunnel?}}}
- GET /v1/events?after&limit -> {items, nextCursor, hasMore}；游标越界 410 {code: "gap", details}
- GET /v1/accounts/{id}/conversations|contacts|conversations/{cid}/members -> {items, nextCursor}
本地读取器的会话 id 以 group: 或 c2c: 开头，名录中的 kind 供未知前缀回退。
写接口（send-tasks、ack、webhooks）也挂上，只为记录“有没有被调用”。
"""
import re
import socket
import threading
import time
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response

TOKEN = "fake-read-token-0123456789"


class FakeState:
    def __init__(self):
        self.events = []
        self.requests = []          # (method, path, query)
        self.states = {"qq-local": {"state": "live", "tunnel": {"state": "connected"}},
                       "qq": {"state": "live"}}
        self.conversations = {"qq-local": [], "qq": []}
        self.contacts = {"qq-local": [], "qq": []}
        self.members = {}
        self.attachments = {}
        self.attachment_content = {}
        self.broken_events = 0      # 接下来几次 /v1/events 返回 200 但不是 JSON

    def add_event(self, account, message=None, type_="message.created", origin="live"):
        cursor = str(len(self.events) + 1)
        payload = {"message": message} if message is not None else {"sourceData": {"kind": "login"}}
        self.events.append({"id": cursor, "eventId": f"{account}:x:{cursor}", "accountId": account,
                            "type": type_, "origin": origin, "source": "local-reader",
                            "sourceCursor": cursor, "sourceKind": type_, "version": 1,
                            "occurredAt": "2026-11-20T01:00:00+00:00",
                            "recordedAt": "2026-11-20T01:00:01+00:00", "payload": payload})
        return cursor


def qq_message(mid, conversation, sender, text, direction="in", mentions=None, kind="text"):
    """qq-local（本人大号，Windows QQNT 本地库只读）消息形状。"""
    shard = "group" if conversation.startswith("group:") else "c2c"
    generation = "g1"
    raw_type = {"text": 1, "image": 2, "file": 3, "voice": 4, "video": 5, "sticker": 6}[kind]
    return {"id": f"{shard}:{generation}:{mid}", "accountId": "qq-local", "conversationId": conversation,
            "kind": kind, "source": "local-reader", "direction": direction, "senderId": sender,
            "timestamp": "2026-11-20T01:00:00+00:00", "text": text, "mentions": mentions, "quote": None,
            "recallState": "unknown", "rawType": raw_type, "appMessageType": None, "parseStatus": "mapped",
            "sourceIds": {"shard": shard, "table": f"{shard}_msg_table", "localId": str(mid),
                          "seq": str(mid), "innerId": None},
            "metadata": {"segments": [{"kind": kind, "rawType": raw_type, "text": text}],
                         "protobufComplete": True, "fingerprint": "a" * 64, "fingerprintVersion": 1,
                         "senderName": "QQ 用户", "generation": generation}}


def bot_message(mid, conversation, sender, text, direction="incoming", user_ids=(), self_=False):
    """Hermes QQ 官方机器人（账号 qq）消息形状；mentions 与 agent-wechat 同构。"""
    return {"id": f"up-{mid}", "accountId": "qq", "conversationId": conversation, "kind": "text",
            "source": "bot", "direction": direction, "senderId": sender,
            "timestamp": "2026-11-20T01:00:00+00:00", "text": text,
            "mentions": {"all": False, "self": self_, "state": "known", "userIds": list(user_ids)},
            "quote": None, "recallState": "not_recalled", "rawType": 1, "appMessageType": None,
            "parseStatus": "mapped", "sourceIds": {"upstreamId": f"up-{mid}", "serverId": "9"}, "metadata": {}}


def error(status, code, message, details=None):
    return JSONResponse(status_code=status, content={"code": code, "message": message,
                                                     "requestId": "r", "details": details or {}})


def make_app(state: FakeState):
    app = FastAPI()

    @app.middleware("http")
    async def record(request: Request, call_next):
        state.requests.append((request.method, request.url.path, str(request.url.query)))
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return error(401, "unauthorized", "Token 无效")
        return await call_next(request)

    @app.get("/v1/health")
    async def health():
        return {"status": "ok", "accounts": state.states}

    @app.get("/v1/events")
    async def events(after: str = "0", limit: int = 100):
        if state.broken_events:
            state.broken_events -= 1
            return PlainTextResponse("<html>bad gateway</html>", status_code=200)
        value, latest = int(after), len(state.events)
        if value < 0 or value > latest:
            return error(410, "gap", "事件游标无效或已超出日志范围",
                         {"requestedCursor": after, "earliestCursor": "1", "latestCursor": str(latest)})
        rows = state.events[value:value + limit + 1]
        items = rows[:limit]
        return {"items": items, "nextCursor": items[-1]["id"] if items else after, "hasMore": len(rows) > limit}

    def page(items):
        return {"items": items, "nextCursor": None}

    @app.get("/v1/accounts/{account}/conversations")
    async def conversations(account: str):
        return page(state.conversations.get(account, []))

    @app.get("/v1/accounts/{account}/contacts")
    async def contacts(account: str):
        return page(state.contacts.get(account, []))

    @app.get("/v1/accounts/{account}/conversations/{conversation}/members")
    async def members(account: str, conversation: str):
        return page(state.members.get((account, conversation), []))

    @app.get("/v1/accounts/{account}/messages/{message_id}/attachments")
    async def list_attachments(account: str, message_id: str):
        return {"items": state.attachments.get((account, message_id), [])}

    @app.get("/v1/accounts/{account}/attachments/{asset_id}/content")
    async def download_attachment(account: str, asset_id: str):
        result = state.attachment_content.get((account, asset_id))
        if result is None:
            return error(409, "attachment_pending", "附件待下载")
        data, mime = result
        return Response(data, media_type=mime)

    @app.post("/v1/accounts/{account}/resolve-target")
    async def resolve(account: str):
        return {"status": "not_found", "targetId": None, "candidates": []}

    # 写接口桩：适配器永远不该调用到这里。
    @app.post("/v1/accounts/{account}/send-tasks", status_code=202)
    async def send(account: str):
        return {"id": "task", "state": "queued"}

    @app.post("/v1/consumers/{consumer}/ack")
    async def ack(consumer: str):
        return {"consumerId": consumer}

    @app.post("/v1/webhooks", status_code=201)
    async def webhook():
        return {}

    return app


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeServer:
    """真实回环 HTTP 服务；可停下再在同一端口重启，模拟断线。"""
    def __init__(self, state=None, port=None):
        self.state = state or FakeState()
        self.port = port or free_port()
        self.server = self.thread = None

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def start(self):
        config = uvicorn.Config(make_app(self.state), host="127.0.0.1", port=self.port,
                                log_level="warning", access_log=False, lifespan="off")
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.time() + 10
        while not self.server.started:
            if time.time() > deadline:
                raise RuntimeError("假服务没有启动")
            time.sleep(.02)
        return self

    def stop(self):
        self.server.should_exit = True
        self.thread.join(10)

    def writes(self):
        return [r for r in self.state.requests
                if not (r[0] == "POST" and re.fullmatch(r"/v1/accounts/[^/]+/resolve-target", r[1]))
                and (r[0] != "GET" or any(p in r[1] for p in ("send-tasks", "consumers", "webhooks")))]
