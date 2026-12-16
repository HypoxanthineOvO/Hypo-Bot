"""助手小号的好友申请：收到更新后拉详情、去重、提醒核心；本人确认后经发送令牌通过。

- 只处理开启发送的助手渠道；本人大号（只读）一律不碰。
- 详情拉取失败记 warning 并登记重试，不影响普通消息消费，也不当成已处理。
- 提醒按 (渠道, 申请, 版本) 去重落盘；核心确认收到才标记已送达，失败下一轮重送。
"""
import asyncio
import hashlib
import json
import time

import httpx
from hypo_agent.schema import AgentError
from .source import OWNER_ACCOUNT, SourceError, log

FRIEND_REQUEST_EVENT = "friend_request.updated"
FETCH_RETRY_DELAYS_S = (5, 15, 60, 300, 900, 1800)
NOTICE_REJECTED = -1
TERMINAL_OPERATION_STATES = {"succeeded", "completed", "done", "accepted", "failed", "rejected", "cancelled",
                             "canceled", "expired", "needs_review", "needs_login"}
OPERATION_POLL_S = (0.3, 0.6, 1.2, 2.0)


def _text(value, limit=500):
    return value.strip()[:limit] if isinstance(value, str) and value.strip() else None


def _source_failure(exc: SourceError) -> AgentError:
    code = f"（{exc.code}）" if exc.code else ""
    if exc.code in ("stale_contact_request", "version_conflict"):
        return AgentError("duplicate", f"好友申请版本已变化{code}，请重新查看最新详情并由本人确认后再通过")
    if exc.code == "idempotency_conflict":
        return AgentError("duplicate", f"幂等键已用于其他申请或版本{code}，请核对原操作状态，勿重复提交")
    if exc.status == 409:
        return AgentError("duplicate", f"好友申请操作冲突{code}，请核对原操作状态")
    if exc.status == 422:
        return AgentError("invalid_request", f"好友申请当前不可操作{code}，请重新查看最新详情")
    if exc.status == 404:
        return AgentError("not_found", f"没有找到这条好友申请或操作{code}")
    if exc.status == 401:
        return AgentError("unauthorized", "微信服务令牌无效或登录已失效", retryable=False)
    if exc.status == 403:
        return AgentError("forbidden", f"微信服务拒绝该请求{code}")
    if exc.status == 400 or exc.code in ("invalid_request", "invalid_id"):
        return AgentError("invalid_request", f"好友申请请求无效{code}")
    retryable = exc.status is None or exc.status >= 500 or exc.status == 429
    return AgentError("unavailable", f"微信服务暂不可用{code}", retryable=retryable)


def operation_result(operation):
    state = str(operation.get("state") or "")
    result = operation.get("result") or {}
    error = operation.get("error") or {}
    failure = operation.get("failure") or operation.get("code")
    if isinstance(error, dict):
        failure = error.get("code") or failure
    if isinstance(result, dict):
        failure = result.get("failureCode") or result.get("errorCode") or result.get("code") or failure
    return {"operation": operation, "operation_id": operation.get("operationId") or operation["id"], "state": state,
            "final": operation.get("final", state.lower() in TERMINAL_OPERATION_STATES), "failure_code": failure}


def idempotency_key(channel_id, request_id, expected_version):
    digest = hashlib.sha256(json.dumps([channel_id, request_id, expected_version]).encode()).hexdigest()
    return f"hypo-agent:contact-accept:{digest[:40]}"


class FriendRequests:
    def __init__(self, adapter, core_http, core_url):
        self.adapter = adapter
        self.core_http = core_http
        self.core_url = core_url.rstrip("/")

    @staticmethod
    def create_tables(db):
        db.execute("CREATE TABLE IF NOT EXISTS wechat_friend_requests("
                   "channel_id TEXT NOT NULL, request_id TEXT NOT NULL, version TEXT NOT NULL, "
                   "notice TEXT NOT NULL, notified INTEGER NOT NULL DEFAULT 0, at REAL NOT NULL, "
                   "PRIMARY KEY(channel_id, request_id, version))")
        db.execute("CREATE TABLE IF NOT EXISTS wechat_friend_request_retry("
                   "channel_id TEXT NOT NULL, request_id TEXT NOT NULL, attempts INTEGER NOT NULL, "
                   "next_at REAL NOT NULL, last_error TEXT, PRIMARY KEY(channel_id, request_id))")

    @property
    def db(self):
        return self.adapter.store.db

    def eligible(self, channel_id):
        pair = self.adapter.bindings.get(channel_id)
        if not pair:
            return False
        binding, channel = pair
        return bool(channel.enabled and channel.seen_from == "assistant" and binding.allow_send
                    and binding.account != OWNER_ACCOUNT)

    def route(self, account):
        pair = self.adapter.routes.get(account) if isinstance(account, str) else None
        if not pair or not self.eligible(pair[1].id):
            return None
        return pair

    # 收事件 -----------------------------------------------------------
    async def on_event(self, event):
        from .service import storage
        pair = self.route(event.get("accountId"))
        if pair is None:
            log.info("跳过好友申请更新：reason=channel_not_assistant_sender")
            return
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        source_data = payload.get("sourceData") if isinstance(payload.get("sourceData"), dict) else {}
        request_id = source_data.get("requestId")
        if type(request_id) not in (str, int) or not str(request_id).strip():
            log.info("跳过好友申请更新：reason=missing_request_id")
            return
        binding, channel = pair
        with storage():
            await self.fetch(channel.id, binding.account, str(request_id).strip())

    async def fetch(self, channel_id, account, request_id):
        try:
            detail = await self.adapter.source.contact_request(account, request_id)
        except Exception as exc:
            reason = getattr(exc, "code", None) or type(exc).__name__
            row = self.db.execute("SELECT attempts FROM wechat_friend_request_retry WHERE channel_id=? AND request_id=?",
                                  (channel_id, request_id)).fetchone()
            attempts = (row[0] if row else 0) + 1
            delay = FETCH_RETRY_DELAYS_S[min(attempts, len(FETCH_RETRY_DELAYS_S)) - 1]
            self.db.execute("INSERT INTO wechat_friend_request_retry VALUES(?,?,?,?,?) "
                            "ON CONFLICT(channel_id, request_id) DO UPDATE SET attempts=excluded.attempts, "
                            "next_at=excluded.next_at, last_error=excluded.last_error",
                            (channel_id, request_id, attempts, time.time() + delay, str(reason)[:80]))
            log.warning("拉取好友申请详情失败，稍后重试：channel=%s cause=%s attempts=%d",
                        channel_id, reason, attempts)
            return None
        # Persist the notice first: if either write fails, a retry remains safe
        # because remember() deduplicates by request and version.
        notice = self.remember(channel_id, account, detail)
        self.db.execute("DELETE FROM wechat_friend_request_retry WHERE channel_id=? AND request_id=?",
                        (channel_id, request_id))
        return notice

    def remember(self, channel_id, account, detail):
        request_id = detail.get("id")
        version = detail.get("version")
        if detail.get("direction") != "incoming" or detail.get("actionable") is not True:
            log.info("跳过好友申请提醒：reason=not_incoming_actionable")
            return None
        if type(version) not in (str, int) or not str(version).strip() or not request_id:
            log.info("跳过好友申请提醒：reason=missing_version")
            return None
        notice = {
            "account": account,
            "request_id": str(request_id),
            "version": str(version),
            "peer_id": _text(detail.get("peerId"), 128),
            "display_name": _text(detail.get("displayName"), 128),
            "nickname": _text(detail.get("nickname"), 128),
            "message": _text(detail.get("message"), 500),
            "state": _text(detail.get("state"), 64),
        }
        inserted = self.db.execute(
            "INSERT OR IGNORE INTO wechat_friend_requests(channel_id, request_id, version, notice, notified, at) "
            "VALUES(?,?,?,?,0,?)",
            (channel_id, notice["request_id"], notice["version"], json.dumps(notice, ensure_ascii=False), time.time()))
        if not inserted.rowcount:
            log.info("跳过好友申请提醒：reason=duplicate_version")
            return None
        return notice

    async def retry_pending(self, limit=20):
        from .service import storage
        with storage():
            rows = self.db.execute(
                "SELECT channel_id, request_id, attempts FROM wechat_friend_request_retry WHERE next_at <= ? "
                "ORDER BY next_at LIMIT ?", (time.time(), limit)).fetchall()
        for channel_id, request_id, attempts in rows:
            pair = self.adapter.bindings.get(channel_id)
            if not pair or not self.eligible(channel_id) or attempts > len(FETCH_RETRY_DELAYS_S):
                with storage():
                    self.db.execute("DELETE FROM wechat_friend_request_retry WHERE channel_id=? AND request_id=?",
                                    (channel_id, request_id))
                if attempts > len(FETCH_RETRY_DELAYS_S):
                    log.warning("好友申请详情多次拉取失败，等待下一次更新事件：channel=%s", channel_id)
                continue
            with storage():
                await self.fetch(channel_id, pair[0].account, request_id)

    # 送核心 -----------------------------------------------------------
    async def flush(self, limit=20):
        from .service import storage
        with storage():
            rows = self.db.execute(
                "SELECT channel_id, request_id, version, notice FROM wechat_friend_requests WHERE notified=0 "
                "ORDER BY at LIMIT ?", (limit,)).fetchall()
        for channel_id, request_id, version, notice in rows:
            pair = self.adapter.bindings.get(channel_id)
            if not pair or not self.eligible(channel_id):
                with storage():
                    self.db.execute("UPDATE wechat_friend_requests SET notified=? WHERE channel_id=? AND request_id=? "
                                    "AND version=?", (NOTICE_REJECTED, channel_id, request_id, version))
                continue
            channel = pair[1]
            try:
                response = await self.core_http.post(
                    f"{self.core_url}/v1/channels/{channel_id}/friend-requests",
                    headers={"Authorization": f"Bearer {channel.token}"}, json=json.loads(notice))
            except httpx.HTTPError as exc:
                log.warning("好友申请提醒送核心失败，下一轮重送：channel=%s cause=%s", channel_id, type(exc).__name__)
                return
            if response.is_success:
                state = 1
            elif response.status_code in (400, 409, 422):
                state = NOTICE_REJECTED
                log.warning("核心拒收好友申请提醒：channel=%s status=%d", channel_id, response.status_code)
            else:
                log.warning("好友申请提醒送核心失败，下一轮重送：channel=%s status=%d", channel_id, response.status_code)
                return
            with storage():
                self.db.execute("UPDATE wechat_friend_requests SET notified=? WHERE channel_id=? AND request_id=? "
                                "AND version=?", (state, channel_id, request_id, version))

    # 核心调用 ---------------------------------------------------------
    def require_channel(self, channel_id):
        if not self.eligible(channel_id):
            raise AgentError("forbidden", "只有开启发送的助手微信渠道可以处理好友申请")
        return self.adapter.bindings[channel_id][0]

    async def list(self, channel_id, *, request_id=None, direction="incoming", actionable=True, limit=50, cursor=None, search=None):
        binding = self.require_channel(channel_id)
        try:
            if request_id:
                return {"item": await self.adapter.source.contact_request(binding.account, request_id)}
            data = await self.adapter.source.contact_requests(binding.account, direction=direction,
                                                              actionable=actionable, limit=limit, cursor=cursor, search=search)
        except SourceError as exc:
            raise _source_failure(exc) from None
        return {"items": data["items"], "next_cursor": data.get("nextCursor")}

    async def operation(self, channel_id, operation_id):
        binding = self.require_channel(channel_id)
        try:
            return operation_result(await self.adapter.senders[channel_id].operation_status(binding.account, operation_id))
        except SourceError as exc:
            raise _source_failure(exc) from None

    async def accept(self, channel_id, request_id, *, expected_version, key=None, privacy=None):
        binding = self.require_channel(channel_id)
        if not isinstance(expected_version, str) or not expected_version.strip():
            raise AgentError("invalid_request", "通过好友申请必须提供 expected_version")
        sender = self.adapter.senders.get(channel_id)
        if sender is None or not sender.has_token:
            raise AgentError("unavailable", "微信发送令牌不可用，无法通过好友申请", retryable=False)
        key = key or idempotency_key(channel_id, request_id, expected_version)
        try:
            operation = await sender.accept_contact_request(
                binding.account, request_id, expected_version=expected_version, idempotency_key=key, privacy=privacy)
        except SourceError as exc:
            raise _source_failure(exc) from None
        for delay in OPERATION_POLL_S:
            if operation_result(operation)["final"]:
                break
            await asyncio.sleep(delay)
            try:
                operation = await sender.operation_status(binding.account, operation.get("operationId") or operation["id"])
            except SourceError as exc:
                log.warning("查询好友申请操作状态失败：channel=%s cause=%s", channel_id, exc.code)
                break
        return {"request_id": request_id, "expected_version": expected_version, "idempotency_key": key,
                **operation_result(operation)}
