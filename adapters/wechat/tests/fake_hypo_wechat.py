"""按真实 Hypo-WeChat API 形状做的本地假服务（只覆盖适配器用到的接口和写接口的桩）。

形状来自 2026-11-20 对本机服务的只读核对：
- GET /v1/health -> {status, accounts: {id: {state, tunnel?}}}
- GET /v1/events?after&limit -> {items, nextCursor, hasMore}；游标越界 410 {code: "gap", details}
- GET /v1/accounts/{id}/conversations|contacts|conversations/{cid}/members -> {items, nextCursor}
社交接口按 v4.8.0 的 NativeOperation 返回账号编号和操作明细。
"""
import base64
import hashlib
import json
from pathlib import Path
import re
import socket
import threading
import time
import uvicorn
from pydantic import ValidationError
from .send_contract import SendRequest
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse

TOKEN = "fake-read-token-0123456789"
SEND_TOKEN = "fake-send-token-9876543210"


ACCOUNT_ID = "account-15245317434815170847"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
PAGE = {"coverage": {"partial": False, "databases": []}, "sourceGeneration": "1", "asOfEventCursor": "1"}


def native_contact(cid):
    return {"id": cid, "username": cid, "displayName": "张三", "nickname": "张三", "remark": None,
            "region": None, "alias": None, "gender": None, "addedAt": None, "source": None,
            "relation": "friend", "labels": [], "signature": None, "starred": False, "blocked": False,
            "privacyVersion": "p-7", "privacy": {"chatsOnly": False, "hideMyPosts": True, "hideTheirPosts": False}}


def native_group(gid):
    return {"id": gid, "roomId": gid, "displayName": "项目组", "name": "项目组", "remark": None,
            "administratorIds": [], "announcement": None, "ownerId": "alice", "myDisplayName": None,
            "canMentionAll": False, "muted": False, "minimized": False, "isInGroup": True, "savedToContacts": True}


class FakeState:
    def __init__(self):
        self.events = []
        self.requests = []          # (method, path, query)
        self.states = {"wechat-local": {"state": "live", "tunnel": {"state": "connected"}},
                       "wechat": {"state": "live"}}
        self.conversations = {"wechat-local": [], "wechat": []}
        self.contacts = {"wechat-local": [], "wechat": []}
        self.members = {}
        self.messages = {}
        self.details = {}
        self.assets = {}
        self.reject_quote_code = None
        self.attachments = {}
        self.attachment_content = {}
        self.broken_events = 0      # 接下来几次 /v1/events 返回 200 但不是 JSON
        self.send_token = SEND_TOKEN
        self.send_allowlist = None
        self.send_sequences = {}
        self.send_tasks = {}
        self.send_by_key = {}
        self.send_calls = []
        self.contact_requests = {}      # (account, request_id) -> detail；值为 int 时按该状态码报错
        self.contact_accepts = []
        self.accept_error = None        # (status, code)
        self.operations = {}
        self.operation_kinds = {}
        self.moment_outcome = None
        self.moment_posts = []
        self.moment_comments = []
        self.moments = {}
        self.notices = {}
        self.social_calls = []
        self.social_outcome = None
        self.actions = []
        self.articles = {}
        self.media_jobs = {}
        self.images = {}
        self.saved = []
        self.packs = []
        self.collection_version = 1
        self.sticker_calls = []
        self.sticker_keys = {}
        self.sticker_full = False
        self.permissions = {TOKEN: {"read", "media"}, SEND_TOKEN: {"read", "media", "send"}}

    @property
    def revision(self):
        return hashlib.sha256(str(self.collection_version).encode()).hexdigest()

    def add_contact_request(self, account, request_id, *, version="1", direction="incoming", actionable=True,
                            display_name="张三", nickname="zhangsan", message="我是张三，请通过"):
        self.contact_requests[(account, request_id)] = {
            "id": request_id, "peerId": f"wxid_peer_{request_id}", "displayName": display_name,
            "nickname": nickname, "message": message, "version": version, "state": "pending",
            "actionable": actionable, "direction": direction, "isContact": False, "attention": actionable,
            "updatedAt": 1797340000, "history": []}

    def add_friend_event(self, account, request_id, origin="live"):
        cursor = str(len(self.events) + 1)
        self.events.append({"id": cursor, "eventId": f"{account}:fr:{cursor}", "accountId": account,
                            "type": "friend_request.updated", "origin": origin, "source": "agent-wechat",
                            "sourceCursor": cursor, "sourceKind": "friend_request.updated", "version": 1,
                            "occurredAt": "2026-11-20T01:00:00+00:00",
                            "recordedAt": "2026-11-20T01:00:01+00:00",
                            "payload": {"sourceData": {"requestId": request_id}}})
        return cursor

    def add_event(self, account, message=None, type_="message.created", origin="live"):
        cursor = str(len(self.events) + 1)
        payload = {"message": message} if message is not None else {"sourceData": {"kind": "login"}}
        self.events.append({"id": cursor, "eventId": f"{account}:x:{cursor}", "accountId": account,
                            "type": type_, "origin": origin, "source": "local-reader",
                            "sourceCursor": cursor, "sourceKind": type_, "version": 1,
                            "occurredAt": "2026-11-20T01:00:00+00:00",
                            "recordedAt": "2026-11-20T01:00:01+00:00", "payload": payload})
        return cursor


def local_message(mid, conversation, sender, text, direction="in", mentions=None, kind="text"):
    """local-reader（本人大号）消息形状。"""
    return {"id": f"message_0.db:Msg_abc:{mid}", "accountId": "wechat-local", "conversationId": conversation,
            "kind": kind, "source": "local-reader", "direction": direction, "senderId": sender,
            "timestamp": "2026-11-20T01:00:00+00:00", "text": text, "mentions": mentions, "quote": None,
            "recallState": "unknown", "rawType": 1, "appMessageType": None, "parseStatus": "mapped",
            "sourceIds": {"shard": "message_0", "table": "Msg_abc", "localId": str(mid), "serverId": str(mid)},
            "metadata": {}}


def agent_message(mid, conversation, sender, text, direction="incoming", user_ids=(), self_=False):
    """agent-wechat（助手小号）消息形状。"""
    return {"id": f"up-{mid}", "accountId": "wechat", "conversationId": conversation, "kind": "text",
            "source": "agent-wechat", "direction": direction, "senderId": sender,
            "timestamp": "2026-11-20T01:00:00+00:00", "text": text,
            "mentions": {"all": False, "self": self_, "source": "msgsource.atuserlist", "state": "known",
                         "userIds": list(user_ids)},
            "quote": None, "recallState": "not_recalled", "rawType": 1, "appMessageType": None,
            "parseStatus": "mapped", "sourceIds": {"upstreamId": f"up-{mid}", "serverId": str(mid)}, "metadata": {}}


def error(status, code, message, details=None):
    return JSONResponse(status_code=status, content={"code": code, "message": message,
                                                     "requestId": "r", "details": details or {}})


def make_app(state: FakeState):
    app = FastAPI()

    @app.middleware("http")
    async def record(request: Request, call_next):
        state.requests.append((request.method, request.url.path, str(request.url.query)))
        path = request.url.path
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        permissions = state.permissions.get(token, set())
        moment = re.fullmatch(r"/v1/accounts/([^/]+)/((?:moments|moment-notices)(?:/.*)?)", path)
        if moment:
            account, resource = moment.groups()
            if request.method == "GET":
                if not ("read" in permissions or "/media/" in resource and "media" in permissions):
                    return error(404, "not_found", "没有读取权限")
            elif account == "wechat-local" or "send" not in permissions:
                return error(404, "not_found", "没有发送权限")
            elif resource != "moment-notices/read" and not request.headers.get("idempotency-key"):
                return error(400, "missing_key", "缺少幂等键")
            return await call_next(request)
        social = re.fullmatch(r"/v1/accounts/([^/]+)/((?:contacts|groups|avatars|contact-labels|contact-requests)"
                              r"(?:/.*)?|conversations/[^/]+(?:/(?:pin|notifications|fold|read-state))?)", path)
        if social:
            account, resource = social.groups()
            writing = request.method != "GET" and not (request.method == "POST" and (
                resource in ("contacts/lookup", "contacts/search") or resource.endswith("/refresh")))
            if writing and (account == "wechat-local" or "send" not in permissions):
                return error(404, "not_found", "没有发送权限")
            if not writing and "read" not in permissions:
                return error(404, "not_found", "没有读取权限")
            unkeyed = resource.startswith("conversations/") and resource.endswith(("/fold", "/read-state"))
            if writing and not unkeyed and not request.headers.get("idempotency-key"):
                return error(400, "missing_key", "缺少幂等键")
            return await call_next(request)
        if "/stickers/" in path or "/jobs/sticker-" in path or "/media/" in path:
            if request.method == "GET" and "/jobs/" not in path:
                allowed = permissions.intersection({"read", "media"})
            else:
                allowed = ("media" if path.endswith("/downloads") else "send") in permissions
            if not allowed or path.startswith("/v1/accounts/wechat-local/") and request.method != "GET":
                return error(404, "not_found", "没有权限")
            return await call_next(request)
        is_send_endpoint = (path.endswith("/send-tasks") or path.startswith("/v1/send-tasks/")
                            or path.endswith(("/accept", "/typing", "/forwards", "/recall")))
        if "/operations/" in path:
            if request.headers.get("authorization") not in {f"Bearer {TOKEN}", f"Bearer {state.send_token or TOKEN}"}:
                return error(401, "unauthorized", "Token 无效")
            return await call_next(request)
        expected = state.send_token if (is_send_endpoint and state.send_token is not None) else TOKEN
        if request.headers.get("authorization") != f"Bearer {expected}":
            return error(401, "unauthorized", "Token 无效")
        return await call_next(request)

    @app.get("/v1/health")
    async def health():
        return {"status": "ok", "accounts": state.states}

    @app.get("/v1/accounts")
    async def accounts():
        items = []
        for account, data in state.states.items():
            local = account == "wechat-local"
            items.append({"id": account, "adapter": "local-reader" if local else "agent-wechat",
                          "collectionState": data.get("state"), "sendState": "disabled" if local else "ready",
                          "upstreamStatus": {"connection": "connected", "authenticated": True},
                          "capabilities": [] if local else [
                              {"direction": "send", "kind": kind, "status": "native", "context": "all"}
                              for kind in ("text", "image", "file", "quote", "mention", "sticker", "voice", "video",
                                           "media_batch", "link", "music", "contact_card", "pat", "group_note")],
                          **{k: v for k, v in data.items() if k != "state"}})
        return {"items": items}

    @app.get("/v1/accounts/{account}/messages/{message_id}")
    async def message(account: str, message_id: str):
        return state.details.get((account, message_id)) or error(404, "not_found", "消息不存在")

    @app.get("/v1/accounts/{account}/attachments/{asset_id}")
    async def asset(account: str, asset_id: str):
        return state.assets.get((account, asset_id)) or error(404, "not_found", "没有附件详情")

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

    def page(items, limit=200, cursor=None):
        start = int(cursor or 0)
        return {"items": items[start:start + limit],
                "nextCursor": str(start + limit) if start + limit < len(items) else None}

    @app.get("/v1/accounts/{account}/messages/{message_id}/attachments")
    async def attachments(account: str, message_id: str):
        result = state.attachments.get((account, message_id), [])
        if isinstance(result, int):
            return error(result, "test_error", "附件查询失败")
        return {"items": result}

    @app.get("/v1/accounts/{account}/attachments/{asset_id}/content")
    async def attachment(account: str, asset_id: str):
        result = state.attachment_content.get((account, asset_id), 404)
        if isinstance(result, int):
            return error(result, "test_error", "附件下载失败")
        if isinstance(result, list):
            return StreamingResponse(iter(result), media_type="application/octet-stream")
        return Response(result, media_type="text/plain")

    @app.get("/v1/accounts/{account}/conversations")
    async def conversations(account: str):
        return page(state.conversations.get(account, []))

    @app.get("/v1/accounts/{account}/contacts")
    async def contacts(account: str):
        return page(state.contacts.get(account, []))

    @app.get("/v1/accounts/{account}/conversations/{conversation}/members")
    async def members(account: str, conversation: str):
        return page(state.members.get((account, conversation), []))

    @app.get("/v1/accounts/{account}/messages")
    async def messages(account: str, conversationId: str, limit: int = 50, cursor: str | None = None,
                       query: str | None = None):
        rows = state.messages.get((account, conversationId), [])
        return page([r for r in rows if not query or query in r["text"]], limit, cursor)

    @app.get("/v1/accounts/{account}/search")
    async def search(account: str, conversationId: str, q: str, limit: int = 50, cursor: str | None = None):
        data = await messages(account, conversationId, limit, cursor, q)
        return {**data, "source": "agent-wechat", "searchScope": "saved_history"}

    @app.get("/v1/accounts/{account}/messages/{message_id}/context")
    async def context(account: str, message_id: str, before: int, after: int):
        target = state.details.get((account, message_id))
        if not target:
            return error(404, "not_found", "消息不存在")
        rows = state.messages[account, target["conversationId"]]
        index = rows.index(target)
        return {"items": rows[max(0, index - before):index + after + 1],
                "coverage": "saved_history_partial", "source": target["source"]}

    def apply_send_step(task, seq):
        if not seq:
            return
        step = seq.pop(0)
        if isinstance(step, dict):
            task.update(step)
            return
        if step.startswith("failed:"):
            task["state"] = "failed"
            task["failure"] = step.split(":", 1)[1]
        elif step == "accepted":
            task["state"] = "accepted"
            task["adapterReceipt"] = {"id": f"wxmsg_{task['id']}"}
        elif step == "sent":
            task["state"] = step
            task["adapterReceipt"] = {"id": f"wxmsg_{task['id']}"}
        else:
            task["state"] = step

    @app.post("/v1/accounts/{account}/send-tasks", status_code=202)
    async def send(account: str, request: Request, idempotency_key: str | None = Header(default=None)):
        body = await request.json()
        try:
            SendRequest.model_validate(body)
        except ValidationError:
            return error(422, "invalid_request", "请求字段无效")
        state.send_calls.append({"account": account, "idempotency_key": idempotency_key, **body})
        if body.get("quote") and state.reject_quote_code:
            return error(400, state.reject_quote_code, "不支持引用该类型消息")
        target = body.get("targetId")
        if state.send_allowlist is not None and target not in state.send_allowlist:
            return error(403, "target_not_allowed", "目标不在发送白名单中")
        if idempotency_key and (account, idempotency_key) in state.send_by_key:
            wire = state.send_tasks[state.send_by_key[(account, idempotency_key)]]["wire"]
            return {"task": wire, "idempotencyKey": idempotency_key} if wire["kind"] == "sticker" else wire
        task_id = f"sndtask_{len(state.send_tasks) + 1}"
        seq = list(state.send_sequences.get(idempotency_key or "")
                   or state.send_sequences.get(target or "")
                   or ["queued", "accepted"])
        wire = {"id": task_id, "accountId": account, "targetId": target, "kind": body.get("kind", "text"),
                "payload": {"text": body.get("text", "")}, "state": "queued"}
        apply_send_step(wire, seq)
        state.send_tasks[task_id] = {"wire": wire, "seq": seq}
        if idempotency_key:
            state.send_by_key[(account, idempotency_key)] = task_id
        return {"task": wire, "idempotencyKey": idempotency_key} if wire["kind"] == "sticker" else wire

    @app.get("/v1/send-tasks/{task_id}")
    async def send_task_status(task_id: str):
        entry = state.send_tasks.get(task_id)
        if not entry:
            return error(404, "not_found", "任务不存在")
        apply_send_step(entry["wire"], entry["seq"])
        return entry["wire"]

    def queued(account, kind, result):
        op_id = f"op_{len(state.operations) + 1}"
        op = {"id": op_id, "accountId": ACCOUNT_ID, "state": "queued", "kind": kind, "result": {},
              "createdAt": "2026-12-15T10:00:00Z", "updatedAt": "2026-12-15T10:00:00Z"}
        state.operation_kinds[account, op_id] = kind
        state.operations[account, op_id] = {**op, "state": "succeeded", "result": result}
        return op

    def posts(account):
        if account not in state.moments:
            state.moments[account] = {"101": {
                "id": "101", "author": "alice", "authorName": "张三", "createdAt": 100, "text": "推荐",
                "kind": "article", "media": [{"index": 0, "kind": "image", "width": 1, "height": 1,
                                               "durationSeconds": None, "full": False}],
                "share": {"kind": "article", "title": "文章", "url": "https://mp.weixin.qq.com/s/test", "source": "公众号"},
                "location": None, "likes": [], "likedByMe": False, "deleted": False,
                "comments": [{"id": "1", "user": "alice", "name": "张三", "text": "你好", "replyTo": None,
                              "at": 101, "imageCount": 0, "stickers": []}]}}
        return state.moments[account]

    def moment_page(rows, before, limit):
        rows = sorted((r for r in rows if not before or int(r["id"]) < int(before)),
                      key=lambda r: int(r["id"]), reverse=True)
        return {"items": rows[:limit], "next": rows[limit-1]["id"] if len(rows) > limit else None}

    @app.get("/v1/accounts/{account}/moments")
    async def feed(account: str, author: str | None = None, before: str | None = None,
                   limit: int = 20, refresh: bool = False):
        rows = [r for r in posts(account).values() if not r["deleted"] and (not author or author == r["author"])]
        return {**moment_page(rows, before, limit), "notice": None}

    @app.get("/v1/accounts/{account}/moments/{mid}")
    async def detail(account: str, mid: str, refresh: bool = False):
        return posts(account).get(mid) or error(404, "not_found", "无此动态")

    @app.get("/v1/accounts/{account}/moments/{mid}/article")
    async def moment_article(account: str, mid: str):
        card = posts(account)[mid]["share"]
        return {"url": card["url"], "title": card["title"], "markdown": "# 正文", "accountName": card["source"]}

    @app.get("/v1/accounts/{account}/moments/{mid}/media/{index}/content")
    async def moment_media(account: str, mid: str, index: int, variant: str = "full"):
        item = posts(account)[mid]
        if item["deleted"] or not 0 <= index < len(item["media"]):
            return error(404, "not_found", "没有媒体")
        media = item["media"][index]
        if variant == "full" and not media["full"]:
            return error(409, "moment_media_full_not_offered", "仅有缩略图")
        if media["kind"] == "video" and variant == "full":
            return Response(b"ftypmp42", media_type="video/mp4")
        return Response(PNG, media_type="image/png")

    @app.post("/v1/accounts/{account}/moments", status_code=202)
    async def publish(account: str, request: Request):
        body = await request.json()
        state.moment_posts.append(body)
        card = body["content"].copy()
        kind = card["kind"]
        paths = []
        if kind == "video" and "paths" in card:
            return error(422, "invalid_request", "视频请用单个 path")
        if (kind == "images" and "paths" in card) or (kind == "video" and "path" in card):
            paths = card.pop("paths") if kind == "images" else [card.pop("path")]
            field = "sources" if kind == "images" else "source"
            if (field in card or not isinstance(paths, list) or not 1 <= len(paths) <= 9
                    or not all(isinstance(p, str) and p for p in paths)):
                return error(422, "invalid_request", "请提供 1–9 张图片或一个视频，不能同时指定上传 ID")
            if not all(Path(p).is_absolute() and Path(p).is_file() for p in paths):
                return error(422, "invalid_attachment_path", "请提供可读的本机绝对路径")
            sources = [f"src_{i}" for i in range(len(paths))]
            card[field] = sources if kind == "images" else sources[0]
        required = {"text": ["text"], "images": ["sources"], "video": ["source"], "article": ["title", "url"],
                    "link": ["title", "url"], "channels_video": ["objectId", "objectNonceId"],
                    "channels_live": ["objectId", "nonceId", "username", "liveId"],
                    "lite_app": ["title", "liteAppId"], "note": ["favoriteId", "items", "title"]}
        if kind not in required or not all(k in card for k in required[kind]) or set(body) - {"content", "mentions", "visibility"}:
            return error(422, "invalid_request", "动态内容无效")
        mid = str(101 + len(posts(account)))
        read_kind = "channels" if kind == "channels_video" else kind
        share = None if kind in ("images", "video", "text") else {
            "kind": read_kind, "title": card.get("title", card.get("description", "")),
            "source": card.get("accountName"), "url": card.get("url")}
        if state.moment_outcome:
            op = queued(account, "moment_post", state.moment_outcome["result"])
            state.operations[account, op["id"]].update(state.moment_outcome)
            op["result"] = {"phase": "pending", "media": len(paths), "uploaded": 0, "remoteOutcome": "not_attempted"}
            return op
        posts(account)[mid] = {
            "id": mid, "author": "me", "authorName": None, "createdAt": 105, "text": card.get("text", ""),
            "kind": read_kind, "share": share, "likes": [], "comments": [], "location": None,
            "likedByMe": False, "deleted": False,
            "media": [{"index": i, "kind": "video" if kind == "video" else "image", "full": True,
                       "durationSeconds": None, "height": None, "width": None} for i in range(len(paths))]}
        op = queued(account, "moment_post", {"phase": "done", "media": len(paths), "uploaded": len(paths),
                                             "remoteOutcome": "accepted", "momentId": mid})
        op["result"] = {"phase": "pending", "media": len(paths), "uploaded": 0, "remoteOutcome": "not_attempted"}
        return op

    @app.delete("/v1/accounts/{account}/moments/{mid}")
    async def delete_moment(account: str, mid: str):
        if posts(account)[mid]["author"] != "me":
            return error(403, "forbidden", "仅可删除自己的动态")
        posts(account)[mid]["deleted"] = True
        return {"id": mid, "profileError": None}

    @app.put("/v1/accounts/{account}/moments/{mid}/like")
    @app.delete("/v1/accounts/{account}/moments/{mid}/like")
    async def like(account: str, mid: str, request: Request):
        item = posts(account)[mid]
        item["likedByMe"] = request.method == "PUT"
        item["likes"] = [{"user": "me", "name": None, "at": 102}] if item["likedByMe"] else []
        return item

    @app.post("/v1/accounts/{account}/moments/{mid}/comments", status_code=202)
    async def comment(account: str, mid: str, request: Request):
        body = await request.json()
        reply = body.get("replyTo")
        if set(body) - {"text", "replyTo"} or reply is not None and not isinstance(reply, str):
            return error(422, "invalid_request", "replyTo 应为评论 ID")
        state.moment_comments.append(body)
        comments = posts(account)[mid]["comments"]
        target = next((c for c in comments if c["id"] == reply), None)
        if reply and not target:
            return error(404, "not_found", "评论不存在")
        cid = str(len(comments) + 1)
        comments.append({"id": cid, "user": "me", "name": None, "text": body["text"], "at": 103,
                         "imageCount": 0, "stickers": [], "replyTo": {"id": reply, "user": target["user"]} if target else None})
        initial = {"momentId": mid, "replyTo": reply, "commentId": None, "comment": None,
                   "remoteOutcome": "not_attempted", "code": None}
        op = queued(account, "moment_comment", {**initial, "commentId": cid, "remoteOutcome": "accepted"})
        op["result"] = initial
        return op

    @app.delete("/v1/accounts/{account}/moments/{mid}/comments/{cid}")
    async def delete_comment(account: str, mid: str, cid: str):
        item = posts(account)[mid]
        item["comments"] = [c for c in item["comments"] if c["id"] != cid or c["user"] != "me"]
        return item

    def notices(account):
        return state.notices.setdefault(account, [{"id": "9", "kind": "like", "momentId": "100", "from": "alice",
            "fromName": None, "text": "", "commentId": None, "replyTo": None, "at": 102, "unread": True, "relatedToMe": True}])

    @app.get("/v1/accounts/{account}/moment-notices")
    async def list_notices(account: str, before: str | None = None, limit: int = 20, unread: bool = False):
        return moment_page([r for r in notices(account) if not unread or r["unread"]], before, limit)

    @app.post("/v1/accounts/{account}/moment-notices/read")
    async def mark_read(account: str):
        rows = notices(account)
        count = sum(r["unread"] for r in rows)
        for row in rows:
            row["unread"] = False
        return {"updated": count, "upTo": 102, "remoteSync": "accepted", "serviceCode": 0}

    @app.post("/v1/accounts/{account}/contacts/search")
    async def search(account: str, request: Request):
        body = await request.json()
        state.social_calls.append(("POST", "contacts/search", body))
        return {"contactId": None, "displayName": body["query"], "recipientRef": "ref:1",
                "expiresAt": int(time.time()) + 600, "request": None,
                "source": "wecom" if body["query"].endswith("@openim") else "wechat"}

    @app.post("/v1/accounts/{account}/contacts/lookup")
    async def lookup(account: str, request: Request):
        return {"items": [native_contact(cid) for cid in (await request.json())["ids"]]}

    @app.get("/v1/accounts/{account}/contacts/{cid}")
    async def contact(account: str, cid: str):
        return native_contact(cid)

    @app.get("/v1/accounts/{account}/contact-labels")
    async def labels(account: str):
        return {"items": [{"id": 7, "name": "同事", "sortOrder": 1}], "refreshPending": False}

    @app.get("/v1/accounts/{account}/groups")
    async def groups(account: str):
        return {**PAGE, **page([native_group("123@chatroom")])}

    @app.get("/v1/accounts/{account}/groups/{gid}")
    async def group(account: str, gid: str):
        return native_group(gid)

    @app.get("/v1/accounts/{account}/groups/{gid}/members/{username}")
    async def member(account: str, gid: str, username: str):
        return {"groupId": gid, "username": username, "coverage": "cached", "state": "present",
                "member": {"username": username, "id": username, "displayName": "张三", "nickname": "张三",
                           "alias": None, "roomDisplayName": None}}

    @app.get("/v1/accounts/{account}/avatars/{cid}")
    @app.get("/v1/accounts/{account}/groups/{cid}/qr-code")
    async def image(account: str, cid: str, request: Request):
        headers = {"x-qr-code-url": "https://example.org/group"} if request.url.path.endswith("/qr-code") else {}
        return Response(PNG, media_type="image/png", headers=headers)

    @app.get("/v1/accounts/{account}/conversations/{cid}")
    async def thread(account: str, cid: str):
        return {"accountId": ACCOUNT_ID, "id": cid, "peerId": cid, "kind": "group", "displayName": "项目组",
                "pinned": False, "muted": False, "folded": False, "avatarMembers": [], "unreadCount": 2,
                "history": {"partial": True}, "readStateVersion": "read-9"}

    @app.post("/v1/accounts/{account}/conversations/{cid}/read-state")
    async def read_state(account: str, cid: str, request: Request):
        body = await request.json()
        state.social_calls.append(("POST", f"conversations/{cid}/read-state", body))
        if body["expectedVersion"] != "read-9":
            return error(409, "version_conflict", "版本已变化")
        return {"readStateVersion": "read-10", "unreadCount": 0}

    async def change(account: str, request: Request):
        resource = request.url.path.split("/", 4)[-1]
        body = json.loads(await request.body() or b"null")
        state.social_calls.append((request.method, resource, body))
        family = resource.split("/")[0]
        if family == "contacts" and request.method == "PATCH" and body["expectedVersion"] != "p-7":
            return error(409, "version_conflict", "版本已变化")
        if resource.startswith("conversations/") and resource.endswith("/fold") and request.headers.get("idempotency-key"):
            return error(400, "unexpected_key", "不支持幂等键")
        result = {}
        if resource.endswith("/members"):
            result = {"partial": True, "members": [{"username": mid, "state": "failed" if i else "succeeded"}
                                                    for i, mid in enumerate(body["members"])]}
        kind = {"groups": "group_mutation", "conversations": "group_mutation"}.get(family, "contact_mutation")
        op = queued(account, kind, result)
        if state.social_outcome:
            state.operations[account, op["id"]].update(state.social_outcome)
        return op

    for method, resources in {
        "POST": ["contact-requests", "contacts/{id}/refresh", "avatars/{id}/refresh", "contact-labels",
                 "contact-labels/refresh", "groups", "groups/{id}/refresh", "groups/{id}/members/refresh",
                 "groups/{id}/members", "groups/{id}/leave"],
        "PATCH": ["contacts/{id}", "contact-labels/{id}", "groups/{id}"],
        "DELETE": ["contacts/{id}", "contact-labels/{id}", "groups/{id}/members", "groups/{id}/announcement"],
        "PUT": ["groups/{id}/my-name", "groups/{id}/announcement", "conversations/{id}/pin",
                "conversations/{id}/notifications", "conversations/{id}/fold"],
    }.items():
        for resource in resources:
            app.add_api_route("/v1/accounts/{account}/" + resource, change, methods=[method], status_code=202)

    @app.get("/v1/accounts/{account}/contact-requests")
    async def contact_requests(account: str, direction: str = "incoming", actionable: str | None = None,
                               limit: int = 50, cursor: str | None = None, search: str | None = None):
        items = [item for (acc, _), item in state.contact_requests.items()
                 if acc == account and isinstance(item, dict) and item["direction"] == direction
                 and (not search or search in item["displayName"] or search in item["message"])
                 and (actionable is None or item["actionable"] == (actionable == "true"))]
        return {**PAGE, **page(items, limit, cursor), "pendingIncomingCount": sum(
            acc == account and isinstance(item, dict) and item["direction"] == "incoming" and item["actionable"]
            for (acc, _), item in state.contact_requests.items())}

    @app.get("/v1/accounts/{account}/contact-requests/{request_id}")
    async def contact_request(account: str, request_id: str):
        item = state.contact_requests.get((account, request_id))
        if item is None:
            return error(404, "not_found", "申请不存在")
        if isinstance(item, int):
            return error(item, "test_error", "申请详情失败")
        return item

    @app.post("/v1/accounts/{account}/contact-requests/{request_id}/accept", status_code=202)
    async def accept_contact(account: str, request_id: str, request: Request,
                             idempotency_key: str | None = Header(default=None)):
        body = await request.json()
        state.contact_accepts.append({"account": account, "request_id": request_id,
                                      "idempotency_key": idempotency_key, **body})
        if state.accept_error:
            status, code = state.accept_error
            return error(status, code, "无法通过")
        item = state.contact_requests.get((account, request_id))
        if not isinstance(item, dict):
            return error(404, "not_found", "申请不存在")
        if body.get("expectedVersion") != item["version"]:
            return error(409, "version_conflict", "版本已变化")
        if not item["actionable"]:
            return error(422, "not_actionable", "申请不可操作")
        return queued(account, "contact_request_accept", {"requestId": request_id})

    @app.put("/v1/accounts/{account}/conversations/{conversation}/typing")
    async def typing(account: str, conversation: str, request: Request):
        body = await request.json()
        state.actions.append(("typing", conversation, body))
        return {"threadId": conversation, **body, "delivered": True, "status": "delivered"}

    @app.post("/v1/accounts/{account}/forwards", status_code=202)
    @app.post("/v1/accounts/{account}/messages/{message_id}/recall", status_code=202)
    async def action(account: str, request: Request, idempotency_key: str = Header(), message_id: str = ""):
        body = await request.json()
        state.actions.append((message_id or "forward", idempotency_key, body))
        op_id = f"action_{len(state.actions)}"
        state.operation_kinds[account, op_id] = "recall" if message_id else "forward"
        state.operations[account, op_id] = {"operationId": op_id, "state": "succeeded", "final": True,
                                            "result": {"ok": True}, "error": None, "raw": {}}
        return {"operationId": op_id, "state": "queued", "final": False}

    @app.get("/v1/accounts/{account}/messages/{message_id}/article")
    async def article(account: str, message_id: str):
        return state.articles[account, message_id]

    @app.post("/v1/accounts/{account}/messages/{message_id}/media-transfers", status_code=202)
    async def transfer(account: str, message_id: str, request: Request):
        state.actions.append(("transfer", message_id, await request.json()))
        return {"id": message_id, "status": "queued"}

    @app.get("/v1/accounts/{account}/messages/{message_id}/image")
    async def image(account: str, message_id: str, quality: str):
        return Response(state.images[account, message_id, quality], media_type="image/png",
                        headers={"x-wechat-image-quality": quality})

    @app.get("/v1/accounts/{account}/media/{mid}/content")
    async def media_content(account: str, mid: str):
        return Response(state.attachment_content[account, mid], media_type="image/png")

    @app.get("/v1/accounts/{account}/stickers/saved")
    async def saved(account: str):
        assert all(re.fullmatch("[0-9a-f]{32}", item["id"]) and item["original"] is None for item in state.saved)
        return {"items": state.saved, "revision": state.revision}

    @app.get("/v1/accounts/{account}/stickers/packs")
    async def packs(account: str):
        return {"items": [{"id": p["id"]} for p in state.packs]}

    @app.get("/v1/accounts/{account}/stickers/packs/{pack}/stickers")
    async def pack_items(account: str, pack: str):
        return {"items": next(p["items"] for p in state.packs if p["id"] == pack)}

    @app.post("/v1/accounts/{account}/stickers/saved")
    @app.post("/v1/accounts/{account}/stickers/sync")
    @app.post("/v1/accounts/{account}/stickers/downloads")
    @app.patch("/v1/accounts/{account}/stickers/saved/{sid}")
    @app.delete("/v1/accounts/{account}/stickers/saved/{sid}")
    async def mutate(account: str, request: Request, sid: str | None = None):
        key = request.headers.get("idempotency-key")
        if not key:
            return error(400, "missing_key", "缺少幂等键")
        if key in state.sticker_keys:
            return state.sticker_keys[key]
        body = await request.json() if await request.body() else None
        match = request.headers.get("if-match")
        state.sticker_calls.append((request.method, body, match))
        job_id = "sticker-" + str(len(state.sticker_calls))
        operation = request.url.path.rsplit("/", 1)[-1] if not sid else request.method
        kind = {"saved": "custom_sticker_add", "PATCH": "custom_sticker_move", "DELETE": "custom_sticker_delete",
                "downloads": "sticker_download", "sync": "sticker_sync"}[operation]
        queued = {"id": job_id, "accountId": "account-15245317434815170847", "kind": kind, "state": "queued"}
        job = dict(queued, state="succeeded")
        if sid:
            if match != f'"{state.revision}"':
                return error(412, "stale_revision", "版本冲突")
            item = next((s for s in state.saved if s["id"] == sid), None)
            if not item:
                return error(404, "not_found", "未收藏")
            state.saved.remove(item)
            if request.method == "PATCH":
                after = body["position"]["afterId"]
                pos = next(i + 1 for i, s in enumerate(state.saved) if s["id"] == after) if after else 0
                state.saved.insert(pos, item)
            state.collection_version += 1
        elif request.url.path.endswith("/saved"):
            source = body["source"]
            if state.sticker_full:
                job.update(state="failed", reason="capacity_exceeded")
            else:
                if source["kind"] == "message":
                    asset = source["assetId"]
                    assert any(a["id"] == asset for a in state.attachments[account, source["messageId"]])
                    content = state.attachment_content[account, asset]
                else:
                    assert source["kind"] == "file" and Path(source["path"]).is_absolute()
                    content = Path(source["path"]).read_bytes()
                state.saved.append({"id": hashlib.md5(content).hexdigest(), "original": None})
                state.collection_version += 1
        state.media_jobs[account, job_id] = job
        state.sticker_keys[key] = queued
        return JSONResponse(status_code=202, content=state.sticker_keys[key])

    @app.get("/v1/accounts/{account}/jobs/{job_id}")
    async def job(account: str, job_id: str):
        return state.media_jobs[account, job_id]

    @app.get("/v1/accounts/{account}/operations/{operation_id}")
    async def operation(account: str, operation_id: str, request: Request):
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        if state.operation_kinds.get((account, operation_id)) and "send" not in state.permissions.get(token, set()):
            return error(404, "not_found", "操作不存在")
        item = state.operations.get((account, operation_id))
        return item if item else error(404, "not_found", "操作不存在")

    @app.post("/v1/consumers/{consumer}/ack")
    async def ack(consumer: str):
        return {"consumerId": consumer}

    @app.post("/v1/accounts/{account}/resolve-target")
    async def resolve(account: str, request: Request):
        name = (await request.json())["name"]
        rows = [r for r in state.contacts[account] if name in r["displayName"]]
        return {"candidates": rows, "targetId": rows[0]["id"] if len(rows) == 1 else None,
                "status": "unique" if len(rows) == 1 else "ambiguous" if rows else "not_found"}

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
        return [r for r in self.state.requests if (r[0] != "GET" and not r[1].endswith("/resolve-target"))
                or any(p in r[1] for p in ("send-tasks", "consumers", "webhooks"))]
