"""从 Hypo-WeChat 读事件，转成原始事件交给核心。

读取位置（Hypo-WeChat 事件日志的游标）存在适配器自己的 adapter.db 里，
和待送事件在同一个库：先入队，再推进游标；中途崩溃时重读的事件按
原始消息 id 去重，不会重复送。核心没确认的事件留在 pending 里重送。

单条事件出错分两类处理：
- 转换失败（坏事件）：跳过，记进 wechat_skipped（只有事件 id 和异常类型），游标照常推进；
- 写库失败（磁盘满、库被锁等）：整页中止，游标不动，下一轮从原游标重读。
  上游游标是页级的，重读整页靠入队按 dedup_key 幂等保证不重复。
"""
import asyncio
from asyncio import CancelledError, Lock, create_task, gather
import hashlib
from itertools import groupby
import json
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from weakref import WeakValueDictionary
from PIL import Image
from pydantic import ConfigDict, ValidationError
from pydantic.alias_generators import to_camel
from hypo_agent.schema.base import CARD_TYPES, MusicCard
from adapters.kit import health as kit_health
from adapters.kit.media import MEDIA_KINDS, STATUS_TEXT
from hypo_agent.schema import AdapterCapabilities, AdapterSend, AdapterSent, AgentError, Health, RawContent, RawEvent, SendStatus
from hypo_agent.shared.partial_send import PartialSend
from hypo_agent.store.labels import is_file_event
from hypo_agent.shared.text_chunks import text_chunks
from .attachments import fetch_files, result_label, transfer_asset
from .friend_requests import FRIEND_REQUEST_EVENT, FriendRequests
from .mapping import file_name, is_recall, message_key, to_raw_event
from .push import WechatEventPusher, diagnostic_id
from .source import SourceError, log
from . import stickers

HEALTHY_STATES = {"live", "catchup", "initial_import"}
STORAGE_ERRORS = (sqlite3.Error, OSError)
MAX_TEXT_BUBBLES = 3
TEXT_LIMIT = 4000
MEDIA_POLL_TIMEOUT_S = 90.0
MULTIPART_STATES = {"submitting_parts", "submitting_parts_last", "submitting_legacy_parts",
                    "submitting_legacy_parts_last"}
ACCEPTED_TASK_STATES = {"accepted", "sent", "delivered"}
FAILED_TASK_STATES = {"failed", "rejected", "cancelled", "expired"}
PARTIAL_PENDING = "微信已发送部分内容，其余内容尚未确认"
PARTIAL_FAILURE = "微信已发送部分内容，其余内容发送失败"
REVIEW_REQUIRED = "needs_review: 微信发送结果不明，需人工核对"
SEND_PENDING = "微信发送任务仍在排队或复核中，结果暂未确认"
OFFLINE_ERRORS = {"account_offline", "account_disconnected", "account_not_connected", "auth_required"}


def _check_image_size(path: Path):
    alternative = "请先切分长图、改用 PDF，或设置 as_file=true 按原文件发送"
    try:
        # 只读文件头，按实际编码区分 JPEG，不依赖文件名推断的 MIME。
        with Image.open(path) as image:
            width, height = image.size
            limit = 64_000_000 if image.format in ("JPEG", "MPO") else 16_777_216
    except Image.DecompressionBombError:
        raise AgentError("invalid_request", f"图片总像素超过微信上限，{alternative}") from None
    except (OSError, ValueError, SyntaxError, EOFError):
        return  # 本机无法识别的格式交给上游判断。
    if max(width, height) > 32768 or width * height > limit:
        raise AgentError("invalid_request", f"图片为 {width}×{height} 像素，微信图片单边不超过 32768 像素，"
                         f"总像素不超过 {limit:,}。整条消息未发送，{alternative}")


def supports(account, kind, context=None):
    """按上游的会话优先级选择能力，渠道级查询覆盖任一可用会话。"""
    if context is None:
        return any(supports(account, kind, scope) for scope in ("direct", "group"))
    matches = {cap.get("context", "all"): cap.get("status") for cap in account.get("capabilities") or ()
               if cap.get("direction") == "send" and cap.get("kind") == kind and cap.get("variant", "all") == "all"}
    return matches.get(context, matches.get("all")) in ("native", "mapped")


def account_health_issue(account):
    health = account.get("health") or {}
    upstream = account.get("upstreamStatus") or {}
    states = {account.get("collectionState"), account.get("status"), account.get("code"),
              health.get("state"), health.get("code"), upstream.get("connection"), upstream.get("code")}
    if "auth_required" in states or account.get("authenticated") is False or upstream.get("authenticated") is False:
        return "auth_required"
    if states & {"disconnected", "offline", "logged_out"}:
        return "disconnected"
    tunnel = account.get("tunnel") or health.get("tunnel") or {}
    tunnel_state = tunnel.get("state") if isinstance(tunnel, dict) else tunnel
    if tunnel_state not in (None, "disabled", "connected"):
        return "tunnel_disconnected"
    return None


def _receipt_id(task: dict, key: str, legacy_keys: tuple[str, ...]) -> str | None:
    receipt = task.get("adapterReceipt")
    receipt = receipt if isinstance(receipt, dict) else {}
    result = receipt.get("result")
    result = result if isinstance(result, dict) else {}
    native = result.get("nativeReceipt")
    candidates = [task.get(key), result.get(key)]
    candidates.extend(receipt.get(field) for field in legacy_keys)
    if isinstance(native, dict):
        candidates.append(native.get(key))
    for value in candidates:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _receipt_message_id(task: dict) -> str:
    return _receipt_id(task, "messageId", ("id", "messageId", "upstreamId", "sendId")) or str(task["id"])


def _receipt_server_id(task: dict) -> str | None:
    return _receipt_id(task, "serverMessageId", ("serverMessageId", "serverId"))


def _failure_code(value):
    if isinstance(value, dict):
        value = value.get("code")
    return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,96}", value) else None


def _rejection(code, status=None):
    if code in {"auth_required", "logged_out", "login_required"}:
        return AgentError("unauthorized", "微信账号登录已失效（auth_required），需要重新扫码登录")
    if code == "unauthorized" or status == 401:
        return AgentError("unauthorized", "Hypo-WeChat 服务令牌无效，请检查发送令牌")
    if code == "target_not_allowed":
        return AgentError("forbidden", "目标会话不在微信服务发送白名单中")
    if code == "scope_denied" or status == 403:
        return AgentError("forbidden", "Hypo-WeChat 服务令牌缺少所需权限")
    if code == "attachment_too_large" or status == 413:
        return AgentError("invalid_request", "附件超过微信服务对此类型的大小上限")
    if code in OFFLINE_ERRORS:
        return ConfirmedNotSent("微信账号离线，未提交发送任务")


def _to_agent_error(exc: SourceError) -> AgentError:
    if error := _rejection(exc.code, exc.status):
        return error
    if exc.code in ("invalid_request", "validation_error") or exc.status in (400, 422):
        return AgentError("invalid_request", str(exc))
    return AgentError("unavailable", str(exc), retryable=True)


class StorageError(Exception):
    """适配器本地库读写失败。code 固定为 storage，cause 是原始异常类型名。"""
    code = "storage"

    def __init__(self, cause):
        super().__init__(cause)
        self.cause = cause


class ConfirmedNotSent(AgentError):
    def __init__(self, message):
        super().__init__("unavailable", message, retryable=False)


class WeChatMusicCard(MusicCard):
    # 核心允许扩展音乐字段，微信只接受这些额外的 MV 参数。
    model_config = ConfigDict(extra="forbid", alias_generator=to_camel, populate_by_name=True)
    subtype: int | None = None
    mv_maker_nickname: str | None = None
    mv_maker_username: str | None = None
    mv_nonce_id: str | None = None
    mv_object_id: str | None = None
    mv_operation_url: str | None = None


class PartialSendError(AgentError):
    def __init__(self, message: str, details: PartialSend):
        super().__init__("duplicate", message)
        self.details = details


@contextmanager
def storage():
    """把本地库的 sqlite3/OSError 统一成 StorageError，调用方据此区分坏事件和存储故障。"""
    try:
        yield
    except StorageError:
        raise
    except STORAGE_ERRORS as exc:
        raise StorageError(type(exc).__name__) from exc


class Directory:
    """会话名和联系人名的缓存；查不到或查询出任何异常时用 id 代替，不影响收消息。"""
    def __init__(self, source, log_key, refresh_s=300.0, retry_after_s=60.0):
        self.source, self.log_key, self.refresh_s, self.retry_after_s = source, log_key, refresh_s, retry_after_s
        self.titles, self.contacts, self.members, self.loaded = {}, {}, {}, {}

    async def _load(self, kind, account, path, target, key_fields, value_fields, *, conversation=None, missing=None):
        stamp = (kind, account, conversation)
        if time.monotonic() - self.loaded.get(stamp, -1e9) < self.refresh_s:
            return
        prefix = (account, conversation) if conversation else (account,)
        fresh = {}
        try:
            async for items in self.source.pages(path):
                for item in items:
                    if item.get("deleted"):
                        continue
                    value = next((item.get(f) for f in value_fields if item.get(f)), missing)
                    if kind == "contacts":
                        value = (item.get("remark"), item.get("displayName"))
                    for f in key_fields:
                        if item.get(f) and value is not None:
                            fresh[(*prefix, str(item[f]))] = value
            for key in list(target):
                if key[:-1] == prefix:
                    del target[key]
            target.update(fresh)
            self.loaded[stamp] = time.monotonic()
            return True
        except Exception as exc:
            # 失败时设置短退避，避免上游名录异常期间每条入站消息都重复拉全量名录。
            self.loaded[stamp] = time.monotonic() - max(0.0, self.refresh_s - min(self.refresh_s, self.retry_after_s))
            # 名录查不到（不可达、坏响应、字段不对）都只影响显示名，退回用 wxid。
            ref = diagnostic_id(self.log_key, f"directory:{kind}:{account}:{conversation or ''}")
            code = getattr(exc, "code", None)
            status = getattr(exc, "status", None)
            safe_codes = {"unreachable", "http_error", "invalid_response", "timeout", "unauthorized", "unavailable"}
            detail = f" code={code}" if isinstance(code, str) and code in safe_codes else ""
            detail += f" status={status}" if isinstance(status, int) else ""
            reason = getattr(exc, "reason", None)
            if reason in ("page_limit", "invalid_page", "non_json"):
                detail += f" reason={reason}"
            log.warning("读取微信名录失败：category=%s ref=%s cause=%s%s", kind, ref, type(exc).__name__, detail)

    async def conversations(self, account):
        return await self._load("conversations", account, f"/v1/accounts/{account}/conversations",
                         self.titles, ("id", "sourceId"), ("title",), missing="")

    async def title(self, account, conversation):
        await self.conversations(account)
        return self.titles.get((account, conversation)) or None

    async def name(self, account, conversation, sender):
        if not sender:
            return None
        await self._load("contacts", account, f"/v1/accounts/{account}/contacts",
                         self.contacts, ("id", "sourceId"), ())
        remark, name = self.contacts.get((account, sender), (None, None))
        if remark or not conversation.endswith("@chatroom"):
            return remark or name
        await self._load("members", account, f"/v1/accounts/{account}/conversations/{conversation}/members",
                         self.members, ("id", "sourceId"), ("remark", "displayName"), conversation=conversation)
        return self.members.get((account, conversation, sender)) or name


class WechatAdapter:
    def __init__(self, config, channels, store, source, core_http, core_url, senders=None, data_dir=None,
                 config_dir="config"):
        self.config, self.store, self.source = config, store, source
        self.data_dir = Path(data_dir).resolve() if data_dir is not None else None
        self.channels = {c.id: c for c in channels}
        self.senders = dict(senders or {})
        self.config_dir = Path(config_dir)
        self.cloud_locks = {}
        self.cloud_workers = {}
        self.cloud_dirty = set()
        self.send_locks: WeakValueDictionary[tuple[str, str], Lock] = WeakValueDictionary()
        self.send_continuations: dict[tuple[str, str], asyncio.Task] = {}
        self.routes = {}
        self.bindings = {}
        for binding in config.channels:
            if binding.channel_id not in self.channels:
                raise ValueError(f"channels.yaml 里没有 {binding.channel_id}")
            channel = self.channels[binding.channel_id]
            self.routes[binding.account] = (binding, channel)
            self.bindings[binding.channel_id] = (binding, channel)
        self.pusher = WechatEventPusher(store, core_http, core_url, config.push_batch_size)
        self.log_key = secrets.token_hex(32)  # 仅在本进程关联日志，不使用上游凭据。
        self.directory = Directory(source, self.log_key)
        self.last_ok = None
        self.last_error = None
        self.accounts = {}
        self.last_health = None
        self.shared_groups = {}
        self.primary_accounts = {}
        for owner, (binding, channel) in self.bindings.items():
            for primary, groups in binding.suppress_places_when_channel_healthy.items():
                primary_binding, primary_channel = self.bindings[primary]
                if channel.seen_from != "owner" or primary_channel.seen_from != "assistant":
                    raise ValueError("动态共群只允许本人只读渠道为助手渠道兜底")
                for group in groups:
                    for channel_id in (owner, primary):
                        if (channel_id, group) in self.shared_groups:
                            raise ValueError("一个共群渠道只能配置一组动态兜底关系")
                        self.shared_groups[channel_id, group] = (owner, primary)
                if primary_channel.enabled:
                    self.primary_accounts[primary] = primary_binding.account
        self.explicit_groups = set(self.shared_groups)
        self.auto_owners = tuple(id for id, (_, channel) in self.bindings.items()
                                 if channel.seen_from == "owner" and channel.enabled)
        self.auto_primaries = {id: binding.account for id, (binding, channel) in self.bindings.items()
                               if channel.seen_from == "assistant" and channel.enabled and self.auto_owners}
        self.primary_accounts.update(self.auto_primaries)
        store.db.execute("CREATE TABLE IF NOT EXISTS wechat_state(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        store.db.execute(
            "CREATE TABLE IF NOT EXISTS wechat_message_refs("
            "account TEXT NOT NULL, place TEXT NOT NULL, server_id TEXT NOT NULL, message_id TEXT NOT NULL, "
            "PRIMARY KEY(account, place, server_id))"
        )
        if self.shared_groups or self.auto_primaries:
            store.db.execute("CREATE TABLE IF NOT EXISTS wechat_shared_seen ("
                             "owner TEXT, place TEXT, message TEXT, at REAL, PRIMARY KEY(owner, place, message))")
            store.db.execute("CREATE INDEX IF NOT EXISTS wechat_shared_seen_at ON wechat_shared_seen(at)")
            store.db.execute("CREATE TABLE IF NOT EXISTS wechat_fallback ("
                             "primary_channel TEXT PRIMARY KEY, started REAL, recovered REAL)")
        if self.auto_primaries:
            store.db.execute("CREATE TABLE IF NOT EXISTS wechat_auto_shared ("
                             "owner TEXT NOT NULL, primary_channel TEXT NOT NULL, group_id TEXT NOT NULL,"
                             "discovered_at REAL NOT NULL, PRIMARY KEY(owner, primary_channel, group_id))")
            for owner, primary, group in store.db.execute(
                    "SELECT owner, primary_channel, group_id FROM wechat_auto_shared ORDER BY discovered_at"):
                if owner in self.auto_owners and primary in self.auto_primaries:
                    self.register_auto_group(owner, primary, group, persist=False)
        # 跳过的坏事件：只记事件 id、异常类型、所在页游标和时间，不记正文。
        store.db.execute("CREATE TABLE IF NOT EXISTS wechat_skipped(event_id TEXT PRIMARY KEY, "
                         "error TEXT NOT NULL, page_cursor TEXT, at TEXT NOT NULL)")
        store.db.execute("CREATE TABLE IF NOT EXISTS wechat_recall_targets ("
                         "account TEXT, conversation TEXT, kind TEXT, target TEXT, occurred_at TEXT, "
                         "PRIMARY KEY(account, conversation, kind, target))")
        if store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wechat_recalls'").fetchone():
            for channel_id, (binding, _) in self.bindings.items():
                store.db.execute("INSERT OR IGNORE INTO wechat_recall_targets "
                                 "SELECT ?, coalesce(conversation_id,''), 'message', message_id, occurred_at "
                                 "FROM wechat_recalls WHERE channel=?", (binding.account, channel_id))
        store.db.execute("CREATE TABLE IF NOT EXISTS wechat_refetch ("
                         "account TEXT, kind TEXT, target TEXT, origin TEXT, occurred_at TEXT, error TEXT, "
                         "PRIMARY KEY(account, kind, target))")
        store.db.execute(
            "CREATE TABLE IF NOT EXISTS wechat_sends("
            "channel_id TEXT NOT NULL, snd_id TEXT NOT NULL, place_id TEXT NOT NULL, "
            "task_id TEXT, state TEXT NOT NULL, channel_message_id TEXT, sent_at TEXT, "
            "PRIMARY KEY (channel_id, snd_id))"
        )
        store.db.execute(
            "CREATE TABLE IF NOT EXISTS wechat_send_plans("
            "channel_id TEXT NOT NULL, snd_id TEXT NOT NULL, place_id TEXT NOT NULL, parts TEXT NOT NULL, "
            "PRIMARY KEY (channel_id, snd_id))"
        )
        if "request_hash" not in {row[1] for row in store.db.execute("PRAGMA table_info(wechat_send_plans)")}:
            store.db.execute("ALTER TABLE wechat_send_plans ADD COLUMN request_hash TEXT")
        FriendRequests.create_tables(store.db)
        self.friend_requests = FriendRequests(self, core_http, core_url)

    # 游标 -------------------------------------------------------------
    def cursor(self):
        with storage():
            row = self.store.db.execute("SELECT value FROM wechat_state WHERE key='cursor'").fetchone()
        return row[0] if row else None

    def set_cursor(self, value):
        with storage():
            self.store.db.execute("INSERT INTO wechat_state VALUES('cursor',?) "
                                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(value),))

    def reset_cursor(self):
        with storage():
            self.store.db.execute("DELETE FROM wechat_state WHERE key IN ('cursor', 'baseline_at')")

    def baseline_at(self):
        with storage():
            row = self.store.db.execute("SELECT value FROM wechat_state WHERE key='baseline_at'").fetchone()
        # 存量库已有游标但没有基线时间，从原游标续读时只按补收窗口判定。
        return int(row[0]) if row else None

    def establish_baseline(self, cursor):
        # 微信发送时间可能只有秒级精度，同一秒内由游标区分已扫过的事件。
        with storage(), self.store.db:
            self.store.db.execute("BEGIN")
            self.set_cursor(cursor)
            self.store.db.execute("INSERT OR REPLACE INTO wechat_state VALUES('baseline_at',?)", (int(time.time()),))

    async def baseline(self):
        """首次启动且 start_from=latest：跳过已有日志，只记位置，不送历史。

        读完整个日志才写一次游标；中途读失败或写库失败都不留半截位置，下一轮从头再找。
        上游说还有下一页却没给出新游标时停下，免得原地打转。
        """
        cursor = "0"
        while True:
            page = await self.source.events(cursor, 1000)
            next_cursor = page.get("nextCursor") or cursor
            if not page.get("hasMore") or str(next_cursor) == str(cursor):
                cursor = next_cursor
                break
            cursor = next_cursor
        self.establish_baseline(cursor)
        log.info("微信适配器首次启动，从事件游标 %s 之后开始读", cursor)

    # 跳过记录 ---------------------------------------------------------
    def record_skip(self, event_id, error, page_cursor):
        """同一事件重读时再次跳过只记一次（event_id 是主键）。写不进去按存储故障处理。"""
        with storage():
            self.store.db.execute(
                "INSERT OR IGNORE INTO wechat_skipped VALUES(?,?,?,?)",
                (str(event_id), error, None if page_cursor is None else str(page_cursor),
                 datetime.now(timezone.utc).isoformat()))

    def skipped_count(self):
        with storage():
            return self.store.db.execute("SELECT COUNT(*) FROM wechat_skipped").fetchone()[0]

    def last_skipped(self):
        with storage():
            row = self.store.db.execute(
                "SELECT event_id, error, page_cursor, at FROM wechat_skipped ORDER BY rowid DESC LIMIT 1").fetchone()
        return dict(zip(("event_id", "error", "page_cursor", "at"), row)) if row else None

    # 收事件 -----------------------------------------------------------
    def accepts_place(self, channel, group):
        binding, _ = self.bindings[channel]
        return (not binding.include_places or group in binding.include_places) and group not in binding.exclude_places

    def register_auto_group(self, owner, primary, group, *, persist=True):
        keys = ((owner, group), (primary, group))
        # Pair discovery respects channel filters and yields to existing explicit bindings.
        if any(key in self.shared_groups or not self.accepts_place(key[0], group) for key in keys):
            return False
        if persist:
            with storage():
                self.store.db.execute("INSERT OR IGNORE INTO wechat_auto_shared VALUES(?,?,?,?)",
                                      (owner, primary, group, time.time()))
        for key in keys:
            self.shared_groups[key] = owner, primary
        return True

    def discover_group(self, primary, group):
        if primary in self.auto_primaries and group.endswith("@chatroom") and (primary, group) not in self.shared_groups:
            for owner in self.auto_owners:
                if self.register_auto_group(owner, primary, group):
                    break

    async def refresh_shared_groups(self):
        for primary, account in self.auto_primaries.items():
            if not await self.directory.conversations(account):
                continue
            groups = {group for listed, group in self.directory.titles if listed == account}
            with storage():
                saved = self.store.db.execute(
                    "SELECT owner, group_id FROM wechat_auto_shared WHERE primary_channel=?", (primary,)).fetchall()
                for owner, group in saved:
                    if group in groups:
                        continue
                    self.store.db.execute("DELETE FROM wechat_auto_shared WHERE owner=? AND primary_channel=? "
                                          "AND group_id=?", (owner, primary, group))
                    for channel in (owner, primary):
                        if ((channel, group) not in self.explicit_groups
                                and self.shared_groups.get((channel, group)) == (owner, primary)):
                            self.shared_groups.pop((channel, group))
            for group in groups:
                self.discover_group(primary, group)

    def primary_online(self, primary):
        account = self.accounts.get(self.primary_accounts.get(primary), {})
        upstream = account.get("upstreamStatus") or {}
        return (self.last_health is not None and time.monotonic() - self.last_health < self.config.health_stale_s
                and account.get("collectionState") == "live" and not account_health_issue(account)
                and upstream.get("connection") in ("connected", "online"))

    def update_fallback(self):
        now = time.time()
        with storage():
            for primary in {*self.auto_primaries, *(pair[1] for pair in self.shared_groups.values())}:
                if self.primary_online(primary):
                    self.store.db.execute("UPDATE wechat_fallback SET recovered=? "
                                          "WHERE primary_channel=? AND recovered IS NULL", (now, primary))
                else:
                    self.store.db.execute("INSERT INTO wechat_fallback VALUES(?,?,NULL) "
                        "ON CONFLICT(primary_channel) DO UPDATE SET started=excluded.started,recovered=NULL "
                        "WHERE recovered IS NOT NULL", (primary, now))
            if self.shared_groups or self.auto_primaries:
                self.store.db.execute("DELETE FROM wechat_shared_seen WHERE at < ?", (now - 86400,))

    def fallback_catchup(self, primary, event, message, *, baseline_at, now):
        window = self.config.fallback_catchup_s
        if not window or event.get("origin") != "catchup":
            return False
        with storage():
            row = self.store.db.execute("SELECT started,recovered FROM wechat_fallback WHERE primary_channel=?",
                                        (primary,)).fetchone()
        if not row:
            return False
        at = datetime.fromisoformat(message.get("timestamp") or event["occurredAt"]).timestamp()
        return (baseline_at is None or baseline_at <= at) and max(row[0] - window, now - window) <= at <= (row[1] or now)

    def recent_catchup(self, event, message, baseline_at, now, *, report_skip=False):
        window = self.config.recent_catchup_s
        if event.get("origin") != "catchup":
            return False
        # occurredAt 是上游事件的时间，旧消息被重新收录时也可能很新。
        stamp = message.get("timestamp")
        if not stamp and event.get("type") == "message.recalled":
            stamp = event.get("occurredAt")
        try:
            at = datetime.fromisoformat(stamp).timestamp()
        except (TypeError, ValueError, OverflowError, OSError):
            reason, delay = "invalid_timestamp", "unknown"
        else:
            delay = f"{now - at:.1f}"
            if not window:
                reason = "disabled"
            elif at < now - window:
                reason = "outside_window"
            elif at > now + 60:
                reason = "future_timestamp"
            elif baseline_at is not None and at < baseline_at:
                reason = "before_baseline"
            else:
                return True
        if report_skip:
            log.info("跳过微信补收事件：reason=%s delay_s=%s window_s=%d", reason, delay, window)
        return False

    def seen(self, channel_id, dedup_key):
        with storage():
            return self.store.db.execute("SELECT 1 FROM pending WHERE channel=? AND dedup_key=?",
                                         (channel_id, dedup_key)).fetchone() is not None

    def enqueue(self, channel_id, raw):
        """入队按 (channel, dedup_key) 幂等：已在 pending（含已确认的）就不再写。"""
        try:
            with storage():
                self.store.enqueue(channel_id, raw)
        except AgentError as exc:
            if exc.error.code != "duplicate":
                raise
            # 同一条消息已经入过队（显示名等可能已变），以库里那份为准，不重复送。

    def message_source(self, event):
        if not isinstance(event, dict) or event.get("type") not in ("message.created", "message.updated", "message.recalled"):
            return None
        account, payload = event.get("accountId"), event.get("payload")
        route = self.routes.get(account) if isinstance(account, str) else None
        message = payload.get("message") if isinstance(payload, dict) else None
        if not route or not isinstance(message, dict) or not message.get("id") or not message.get("conversationId"):
            return None
        binding, channel = route
        conversation = str(message["conversationId"])
        if self.accepts_place(channel.id, conversation):
            return binding, channel, message, conversation
        return None

    def _record_recall(self, account, conversation, kind, target, occurred):
        with storage():
            self.store.db.execute("INSERT OR IGNORE INTO wechat_recall_targets VALUES(?,?,?,?,?)",
                                  (account, conversation, kind, target, occurred))

    def _recall(self, account, conversation, message_id, server_id=""):
        with storage():
            return self.store.db.execute(
                "SELECT occurred_at FROM wechat_recall_targets WHERE account=? AND "
                "((conversation IN (?, '') AND kind='message' AND target=?) OR "
                "(conversation=? AND kind='server' AND target=?)) LIMIT 1",
                (account, conversation, message_id, conversation, server_id)).fetchone()

    def _original(self, channel_id, message_id):
        with storage():
            row = self.store.db.execute("SELECT event FROM pending WHERE channel=? AND dedup_key=?",
                (channel_id, message_key(channel_id, {"id": message_id}))).fetchone()
        return RawEvent.model_validate_json(row[0]) if row else None

    def normalize_message(self, event):
        """撤回通知可能使用独立的本地编号。先记服务器号，等原件出现再归到原消息。"""
        account, payload = event["accountId"], event["payload"]
        binding, channel = self.routes[account]
        message = payload.get("message") or {}
        data = payload.get("sourceData") or {}
        message_id = str(message.get("id") or data.get("messageId") or "")
        conversation = str(message.get("conversationId") or data.get("conversationId") or "")
        occurred = event.get("occurredAt") or message.get("timestamp")
        if not message_id:
            return None
        server_id = str((message.get("sourceIds") or {}).get("serverId") or "")
        if is_recall(message, event["type"] == "message.recalled"):
            notice = (message.get("metadata") or {}).get("recall") or {}
            target = str(notice.get("newmsgid") or notice.get("msgid") or notice.get("oldmsgid") or "")
            if target and target != "0" and conversation:
                self._record_recall(account, conversation, "server", target, occurred)
                ref = self._resolve_quote_ref(binding, conversation, target)
                if not ref.get("messageId") and not self._original(channel.id, message_id):
                    return None
                message_id = ref.get("messageId", message_id)
                server_id = target
            original = self._original(channel.id, message_id)
            if original and (not conversation or original.place.id == conversation):
                conversation = original.place.id
                message = dict(message, senderId=original.sender.account)
        else:
            if not conversation or not self.accepts_place(channel.id, conversation):
                return None
            self.remember_message_ref(account, conversation, message)
            recalled = self._recall(account, conversation, message_id, server_id)
            if not recalled:
                return event
            occurred = recalled[0] or occurred
        self._record_recall(account, conversation, "message", message_id, occurred)
        with storage():
            self.store.db.execute("DELETE FROM wechat_refetch WHERE account=? AND target=? "
                                  "AND kind IN ('message','attachment')", (account, message_id))
        if not conversation:
            return None
        recall = dict(message, id=message_id, conversationId=conversation, kind="recall",
                      sourceIds={"serverId": server_id})
        return dict(event, type="message.recalled", occurredAt=occurred, payload={"message": recall})

    def target(self, event, baseline_at, now):
        source = self.message_source(event)
        if not source:
            return None
        binding, channel, message, conversation = source
        origin = event.get("origin", "live")
        shared = self.shared_groups.get((channel.id, conversation))
        if shared and channel.id == shared[0]:
            catchup = self.fallback_catchup(shared[1], event, message,
                                            baseline_at=None if self.config.forward_history else baseline_at, now=now)
            if self.primary_online(shared[1]) and not catchup:
                if origin == "catchup":
                    log.info("跳过微信共群补收事件：reason=primary_online_outside_fallback")
                return None
            if origin == "catchup" and not catchup and not self.config.forward_history:
                log.info("跳过微信共群补收事件：reason=outside_fallback window_s=%d", self.config.fallback_catchup_s)
        else:
            catchup = self.recent_catchup(event, message, baseline_at, now,
                                          report_skip=not self.config.forward_history)
        if not self.config.forward_history and origin != "live" and not catchup:
            return None
        return source

    async def convert(self, event, binding, channel, message, conversation):
        try:
            title = await self.directory.title(binding.account, conversation)
            if (channel.seen_from == "assistant" and conversation.endswith("@chatroom")
                    and (not title or "@chatroom" in title)):
                shared = self.shared_groups.get((channel.id, conversation))
                owners = (shared[0],) if shared else self.auto_owners
                for owner in owners:
                    fallback = await self.directory.title(self.bindings[owner][0].account, conversation)
                    if fallback and "@chatroom" not in fallback:
                        title = fallback
                        break
        except Exception as exc:
            log.warning("查名录失败，用 id 代替：%s", type(exc).__name__)
            title = None
        try:
            name = await self.directory.name(binding.account, conversation, str(message.get("senderId") or ""))
        except Exception as exc:
            log.warning("查发言人名录失败，用 id 代替：%s", type(exc).__name__)
            name = None
        recalled = event.get("type") == "message.recalled"
        files, file_text, statuses = [], None, []
        kind = message.get("kind")
        if kind in MEDIA_KINDS and not is_recall(message, recalled):
            filename = file_name(message) if kind == "file" else None
            batch = await self.fetch_attachments(channel.id, message["id"], filename=filename,
                hints=(event.get("payload") or {}).get("attachments") or ())
            if kind == "file":
                preferred_name = filename if len(batch.items) == 1 else None
                labels = [result_label(result, preferred_name) for result in batch.items]
                file_text = "\n".join(dict.fromkeys(labels))
                if message.get("text") and self.accounts.get(binding.account, {}).get("adapter") == "wechat-bot-official":
                    file_text = message["text"] + "\n" + file_text
            else:
                statuses = [STATUS_TEXT[result.status] for result in batch.items
                            if result.status in STATUS_TEXT and result.status != "not_found"]
            files = [result.content for result in batch.items if result.content is not None]
        quote = message.get("quote")
        if isinstance(quote, dict) and not (quote.get("messageId") or quote.get("id")):
            server_id = str(quote.get("serverId") or quote.get("svrid") or "").strip()
            if server_id:
                ref = await self._find_quote(binding, conversation, server_id)
                if ref.get("messageId"):
                    message = dict(message, quote=dict(quote, messageId=ref["messageId"]))
        raw = to_raw_event(binding, channel, message, place_title=title, sender_name=name,
                          fallback_time=event.get("occurredAt"), recalled=recalled, file_text=file_text)
        if statuses:
            raw.content[0].text += "\n[" + "；".join(dict.fromkeys(statuses)) + "，可按消息编号补查]"
        if files:
            origins = {r.content.path: r.sticker_origin.model_dump() for r in batch.items if r.sticker_origin}
            if origins:
                raw.metadata["sticker_origins"] = origins
        raw.content.extend(files)
        return raw

    @property
    def files_root(self):
        store_dir = self.data_dir or Path(self.store.path).resolve().parent
        return store_dir.parent / "files"

    async def fetch_attachments(self, channel_id, message_id, *, account=None, filename=None, hints=(),
                                quality=None, asset_id=None, allow_empty=False):
        binding, _ = self.bindings[channel_id]
        if account is not None and account != binding.account:
            raise AgentError("not_found", "该账号与消息渠道不匹配")
        original = self._original(channel_id, message_id)
        if ((original and self._recall(binding.account, original.place.id, message_id))
                or self.seen(channel_id, message_key(channel_id, {"id": message_id}, True))):
            raise AgentError("not_found", "该附件所在的消息已撤回")
        if quality:
            asset_id = await transfer_asset(self.source, binding.account, message_id, quality, asset_id,
                                            binding.send_poll_timeout_s, binding.send_poll_interval_s)
        return await fetch_files(self.source, self.files_root, channel_id, binding.account, message_id,
                                 quality=quality, asset_id=asset_id,
                                 allow_empty=allow_empty and not (original and is_file_event(original)),
                                 max_bytes=self.config.attachment_max_bytes, filename=filename, hints=hints,
                                 retry_delays=self.config.attachment_pending_retry_delays_s,
                                 on_demand=self.accounts.get(binding.account, {}).get("adapter") == "wechat-bot-official")

    def remember_message_ref(self, account, place, message):
        source_ids = message.get("sourceIds")
        server_id = source_ids.get("serverId") if isinstance(source_ids, dict) else None
        msg_id = message.get("id")
        if type(server_id) not in (str, int) or str(server_id).strip() in ("", "0"):
            return
        if not isinstance(msg_id, str) or not msg_id.strip():
            return
        with storage():
            self.store.db.execute(
                "INSERT INTO wechat_message_refs VALUES(?,?,?,?) "
                "ON CONFLICT(account, place, server_id) DO NOTHING",
                (account, place, str(server_id).strip(), msg_id.strip()),
            )

    async def _refetch(self, event, kind, target, hints=()):
        account = event["accountId"]
        channel = self.routes[account][1]
        key = account, kind, target
        try:
            if kind in ("message", "update"):
                message = await self.source.message(account, target)
                if (not isinstance(message, dict) or message.get("id") != target
                        or message.get("accountId", account) != account or not message.get("conversationId")):
                    raise SourceError("invalid_response", "微信消息详情不完整")
                detailed = dict(event, type="message.updated" if kind == "update" else "message.created",
                                payload={"message": message})
                await self.handle(detailed, self.baseline_at(), time.time())
            elif kind == "asset":
                asset = await self.source.asset(account, target)
                if (not isinstance(asset, dict) or asset.get("accountId", account) != account
                        or asset.get("id") != target or not asset.get("messageId")):
                    raise SourceError("invalid_response", "微信附件详情不完整")
                await self._refetch(event, "attachment", str(asset["messageId"]), [asset])
            else:
                await self._supplement(channel, target, event.get("occurredAt"), hints)
        except SourceError as exc:
            with storage():
                self.store.db.execute("INSERT OR REPLACE INTO wechat_refetch VALUES(?,?,?,?,?,?)",
                    (*key, event.get("origin", "live"), event.get("occurredAt"), exc.code))
            return
        # Only forget the retry after the original or supplement has been durably enqueued.
        with storage():
            self.store.db.execute("DELETE FROM wechat_refetch WHERE account=? AND kind=? AND target=?", key)

    async def forward_attachment_update(self, event):
        account = event.get("accountId")
        if account not in self.routes:
            log.info("跳过微信附件状态更新：reason=account_unbound")
            return
        payload = event.get("payload") or {}
        data = payload.get("sourceData") or {}
        messages = {}
        for asset in payload.get("attachments") or ():
            if (not isinstance(asset, dict) or asset.get("status") != "available"
                    or asset.get("accountId", account) != account):
                continue
            message_id = asset.get("messageId") or data.get("messageId")
            if type(message_id) in (str, int) and str(message_id).strip():
                messages.setdefault(str(message_id), []).append(asset)
        if not messages and not payload.get("attachments") and (
                event.get("sourceKind") in ("media.ready", "media.available") or payload.get("attachmentStatus")
                or data.get("assetId")):
            if data.get("messageId"):
                messages[str(data["messageId"])] = []
            elif data.get("assetId"):
                return await self._refetch(event, "asset", str(data["assetId"]))
        if not messages:
            log.info("跳过微信附件状态更新：reason=no_available_assets")
        for message_id, hints in messages.items():
            await self._refetch(event, "attachment", message_id, hints)

    async def _supplement(self, channel, message_id, occurred_at, hints):
        key = message_key(channel.id, {"id": message_id})
        original = self._original(channel.id, message_id)
        account = self.bindings[channel.id][0].account
        if not original:
            log.info("跳过微信附件状态更新：reason=missing_original")
            return
        if self._recall(account, original.place.id, message_id) or self.seen(channel.id, key + ":recall"):
            log.info("跳过微信附件状态更新：reason=recalled")
            return
        if not self.accepts_place(channel.id, original.place.id):
            log.info("跳过微信附件状态更新：reason=place_excluded")
            return
        if original.passive_system:
            log.info("跳过微信附件状态更新：reason=passive_original")
            return
        # A transient error goes into the durable queue instead of blocking this page with sleeps.
        batch = await fetch_files(self.source, self.files_root, channel.id, account, message_id,
                                  self.config.attachment_max_bytes, hints=hints,
                                  available_only=True, defer_transient=True)
        if any(item.status == "storage_error" for item in batch.items):
            raise StorageError("attachment_storage_error")
        known_paths = {part.path for part in original.content if part.path}
        for item in batch.items:
            part = item.content
            if not part or part.path in known_paths:
                continue
            digest = hashlib.sha256(json.dumps([key, part.path]).encode()).hexdigest()
            supplement_key = f"{channel.id}:attachment-update:{digest}"
            if self.seen(channel.id, supplement_key):
                log.info("跳过微信附件补记：reason=duplicate_supplement")
                continue
            self.enqueue(channel.id, RawEvent(
                dedup_key=supplement_key, occurred_at=occurred_at or original.occurred_at,
                seen_from=original.seen_from, from_self=original.from_self,
                place=original.place, sender=original.sender,
                metadata={"sticker_origins": {part.path: item.sticker_origin.model_dump()}} if item.sticker_origin else {},
                reply_to=message_id, content=[RawContent(type="text", text="[补收附件]"), part]))

    async def _refresh_stickers(self, channel):
        try:
            while channel in self.cloud_dirty:
                await asyncio.sleep(0.35)
                self.cloud_dirty.discard(channel)
                try:
                    await stickers.run(self, channel, stickers.CloudRequest(action="reconcile", key="event"),
                                       background=True)
                except Exception as exc:
                    log.warning("微信收藏变更对账失败：%s", exc.code if isinstance(exc, SourceError) else type(exc).__name__)
        finally:
            self.cloud_workers.pop(channel, None)

    async def handle(self, event, baseline_at, now):
        """处理一条事件。转换失败抛原异常（坏事件）；写库失败抛 StorageError。"""
        if isinstance(event, dict) and event.get("type") == "sticker-collections.changed":
            pair = self.routes.get(event.get("accountId"))
            if pair and pair[1].id in self.senders:
                channel = pair[1].id
                self.cloud_dirty.add(channel)
                if channel not in self.cloud_workers:
                    self.cloud_workers[channel] = create_task(self._refresh_stickers(channel))
            return None
        if isinstance(event, dict) and event.get("type") == "attachment.updated":
            await self.forward_attachment_update(event)
            return None
        if isinstance(event, dict) and event.get("type") == FRIEND_REQUEST_EVENT:
            await self.friend_requests.on_event(event)
            return None
        if not isinstance(event, dict) or event.get("type") not in ("message.created", "message.updated", "message.recalled"):
            return None
        if event.get("accountId") not in self.routes or not isinstance(event.get("payload"), dict):
            return None
        payload = event["payload"]
        message = payload.get("message") or {}
        if event["type"] in ("message.created", "message.updated") and not (message.get("id") and message.get("conversationId")):
            target = str((payload.get("sourceData") or {}).get("messageId") or message.get("id") or "")
            if not target:
                raise ValueError("缺少微信消息编号")
            return await self._refetch(event, "update" if event["type"] == "message.updated" else "message", target)
        event = self.normalize_message(event)
        if not event:
            return None
        target = self.target(event, baseline_at, now)
        if target is None:
            return None
        binding, channel, message, conversation = target
        if event["type"] == "message.created" and (event.get("origin", "live") == "live"
                or self.recent_catchup(event, message, baseline_at, now)):
            self.discover_group(channel.id, conversation)
        if event["type"] == "message.updated":
            digest = hashlib.sha256(json.dumps(message, sort_keys=True).encode()).hexdigest()
            update_key = f"{channel.id}:message-update:{message['id']}:{digest}"
            if self.seen(channel.id, update_key):
                return None
            raw = await self.convert(event, *target)
            raw.dedup_key = update_key
            raw.reply_to = message["id"]
            raw.passive_system = True
            raw.mentions_assistant = raw.mentions_owner = False
            raw.mentions_owner_explicit = None
            raw.content[0].text = "[消息更新] " + raw.content[0].text
            self.enqueue(channel.id, raw)
            return raw
        if self.seen(channel.id, message_key(channel.id, message, event.get("type") == "message.recalled")):
            return None
        shared = self.shared_groups.get((channel.id, conversation))
        server_id = str((message.get("sourceIds") or {}).get("serverId") or "")
        owner = shared[0] if shared else channel.id if channel.id in self.auto_owners and self.auto_primaries else None
        # Keep the first owner copy's receipt even if the assistant has not discovered the room yet.
        if owner and conversation.endswith("@chatroom") and server_id.isdigit() and int(server_id) > 0:
            recalled = is_recall(message, event.get("type") == "message.recalled")
            key = (owner, conversation, f"{server_id}:{int(recalled)}")
            if shared:
                with storage():
                    if self.store.db.execute("SELECT 1 FROM wechat_shared_seen WHERE owner=? AND place=? AND message=?",
                                             key).fetchone():
                        return None
        else:
            key = None
        raw = await self.convert(event, *target)
        if key:
            with storage(), self.store.db:
                self.store.db.execute("BEGIN")
                claimed = self.store.db.execute(
                    "INSERT OR IGNORE INTO wechat_shared_seen VALUES(?,?,?,?)", (*key, time.time()))
                if shared and not claimed.rowcount:
                    return None
                self.enqueue(channel.id, raw)
        else:
            self.enqueue(channel.id, raw)
        return raw

    async def retry_refetch(self, retry_before):
        with storage():
            rows = self.store.db.execute(
                "SELECT account, kind, target, origin, occurred_at FROM wechat_refetch "
                "WHERE rowid<=? ORDER BY rowid LIMIT 3", (retry_before,)).fetchall()
        for account, kind, target, origin, occurred in rows:
            route = self.routes.get(account)
            if route and not (kind == "message" and self._original(route[1].id, target)):
                await self._refetch({"accountId": account, "origin": origin, "occurredAt": occurred}, kind, target)
            else:
                with storage():
                    self.store.db.execute("DELETE FROM wechat_refetch WHERE account=? AND kind=? AND target=?",
                                          (account, kind, target))

    async def poll_once(self):
        """读一页；返回是否还有下一页。

        写库失败时抛 StorageError，本页游标不推进；已写进去的事件重读时按 dedup_key 去重。
        """
        cursor = self.cursor()
        if cursor is None:
            if self.config.start_from == "latest":
                await self.baseline()
            else:
                self.establish_baseline("0")
            cursor = self.cursor()
        page = await self.source.events(cursor, self.config.page_limit)
        with storage():
            retry_before = self.store.db.execute("SELECT max(rowid) FROM wechat_refetch").fetchone()[0]
        items = page.get("items", [])
        baseline_at, now = self.baseline_at(), time.time()
        if any(isinstance(event, dict) and event.get("type") == "account.status" for event in items):
            try:
                await self.refresh_health()
            except SourceError:
                self.last_health = None
            self.update_fallback()
        # 同页优先处理助手渠道，在线状态未知时由 serverId 判重，保留本人的独有消息。
        indexed = list(enumerate(items))
        if self.auto_primaries:
            owners = {self.bindings[owner][0].account for owner in self.auto_owners}
            indexed.sort(key=lambda pair: isinstance(pair[1], dict) and str(pair[1].get("accountId")) in owners)
        for index, event in indexed:
            try:
                await self.handle(event, baseline_at, now)
            except (StorageError, *STORAGE_ERRORS) as exc:
                cause = exc.cause if isinstance(exc, StorageError) else type(exc).__name__
                raise StorageError(cause) from exc
            except Exception as exc:
                # 坏事件（缺字段、类型不对等）不能卡住整条流：跳过这一条，游标照常推进；
                # 私有数据库保留原始编号；日志只记分类、指纹和异常类型。
                event_id = event.get("id") if isinstance(event, dict) else None
                skip_id = event_id if event_id is not None else f"{cursor}#{index}"
                ref = diagnostic_id(self.log_key, f"event:{skip_id}")
                log.warning("跳过无法转换的事件：category=conversion ref=%s cause=%s", ref, type(exc).__name__)
                self.record_skip(skip_id, type(exc).__name__, cursor)
        next_cursor = page.get("nextCursor")
        if next_cursor:
            self.set_cursor(next_cursor)
        if retry_before is not None:
            await self.retry_refetch(retry_before)
        self.last_ok, self.last_error = time.monotonic(), None
        # 上游说还有下一页却没给出新游标时停下，免得在同一页上空转。
        return bool(page.get("hasMore")) and bool(next_cursor) and str(next_cursor) != str(cursor)

    async def refresh_health(self):
        self.last_health = None
        self.accounts = await self.source.accounts()
        self.last_health = time.monotonic()

    async def ensure_health(self):
        if self.last_health is None or time.monotonic() - self.last_health >= self.config.health_stale_s:
            try:
                await self.refresh_health()
            except SourceError as exc:
                raise _to_agent_error(exc) from None

    async def flush(self, *, max_batches=None):
        async def send(channel):
            try:
                with storage():
                    await self.pusher.flush(channel.id, channel.token, max_batches=max_batches)
            except AgentError:
                # WechatEventPusher 已记录失败，未确认事件仍留在队列里。
                pass
            except StorageError as exc:
                self.last_error = exc.code
                log.warning("送核心时本地库读写失败（%s），下一轮重试：%s", channel.id, exc.cause)

        await asyncio.gather(*(send(channel) for channel in self.channels.values()
                               if channel.enabled and channel.id in self.bindings))
        try:
            await self.friend_requests.flush()
        except StorageError as exc:
            log.warning("好友申请提醒读写本地库失败，下一轮重试：%s", exc.cause)

    async def step(self):
        batch_size = self.pusher.batch_size
        page_batches = (self.config.page_limit + batch_size - 1) // batch_size
        health_error = None
        try:
            try:
                await self.refresh_health()
            except SourceError as exc:
                self.last_health = None
                health_error = exc.code
            await self.refresh_shared_groups()
            self.update_fallback()
            while await self.poll_once():
                await self.flush(max_batches=page_batches)
            await self.flush(max_batches=page_batches)
            await self.friend_requests.retry_pending(limit=3)
            self.last_error = health_error
        except SourceError as exc:
            self.last_error = exc.code
            log.warning("读取 Hypo-WeChat 失败：%s", exc.code)
        except StorageError as exc:
            self.last_error = exc.code
            log.warning("写入本地库失败，本页游标不推进，下一轮重读：%s", exc.cause)
        await self.flush(max_batches=page_batches)

    async def run(self):
        while True:
            try:
                await self.step()
            except Exception as exc:
                # 意料之外的异常不能让收取循环永久停住：记下类型，下一轮再来。
                self.last_error = type(exc).__name__
                log.warning("收取一轮失败，下一轮重试：%s", type(exc).__name__)
            await asyncio.sleep(self.config.poll_interval_s)

    # 发送 -------------------------------------------------------------
    def can_send(self, channel_id) -> bool:
        pair = self.bindings.get(channel_id)
        if not pair:
            return False
        binding, channel = pair
        sender = self.senders.get(channel_id)
        account = self.accounts.get(binding.account, {})
        return bool(channel.enabled and channel.seen_from != "owner" and binding.allow_send
                    and sender is not None and sender.has_token and account.get("adapter") != "local-reader"
                    and account.get("sendState") != "disabled"
                    and supports(account, "text"))

    def capabilities(self, channel_id) -> AdapterCapabilities:
        binding, _ = self.bindings[channel_id]
        account = self.accounts.get(binding.account, {})
        enabled = self.can_send(channel_id)
        # The core leaves the default text budget unsplit. Only this plan cuts WeChat bubbles.
        return AdapterCapabilities(can_send=enabled, read_only=not enabled, render_markdown_plain=enabled,
            can_send_file=enabled and binding.allow_send_files and any(
                supports(account, kind) for kind in ("file", "image", "video", "voice", "media_batch")),
            can_send_sticker=enabled and supports(account, "sticker"),
            adapter_kind="wechat", supports_refetch=True,
            supports_typing=enabled, supports_contact_requests=enabled)

    def _get_send_row(self, channel_id: str, snd_id: str):
        with storage():
            return self.store.db.execute(
                "SELECT place_id, task_id, state, channel_message_id, sent_at "
                "FROM wechat_sends WHERE channel_id=? AND snd_id=?",
                (channel_id, snd_id),
            ).fetchone()

    def _save_send_row(self, channel_id: str, snd_id: str, place_id: str, task_id: str | None,
                       state: str, channel_message_id: str | None = None, sent_at: str | None = None):
        with storage():
            self.store.db.execute(
                "INSERT INTO wechat_sends(channel_id, snd_id, place_id, task_id, state, channel_message_id, sent_at) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(channel_id, snd_id) DO UPDATE SET "
                "task_id=COALESCE(excluded.task_id, wechat_sends.task_id), state=excluded.state, "
                "channel_message_id=COALESCE(excluded.channel_message_id, wechat_sends.channel_message_id), "
                "sent_at=COALESCE(excluded.sent_at, wechat_sends.sent_at) WHERE wechat_sends.state!='sent'",
                (channel_id, snd_id, place_id, task_id, state, channel_message_id, sent_at),
            )

    @staticmethod
    def _terminal_task_error(task: dict) -> AgentError | None:
        state = task.get("state")
        if state in FAILED_TASK_STATES:
            failure = _failure_code(task.get("failure")) or state
            if failure in ("uncertain", "delivery_uncertain", "outcome_unknown", "upstream_outcome_unknown",
                           "send_timeout", "timeout", "idempotency_conflict") or task.get("status") == 409:
                return AgentError("unavailable", "微信发送结果未确认", retryable=True)
            return (_rejection(failure, task.get("status"))
                    or ConfirmedNotSent(f"微信发送任务确认未发送（{failure}）"))
        if state == "uncertain":
            return AgentError("unavailable", "微信发送结果暂未确认", retryable=True)
        return None

    def _resolve_send_file(self, raw_path: str | None) -> Path:
        if not raw_path or not raw_path.strip():
            raise AgentError("invalid_request", "待发送附件路径不能为空")
        candidate = Path(raw_path).expanduser()
        if candidate.is_absolute():
            resolved = candidate.resolve()
            if resolved.is_file():
                return resolved
            raise AgentError("not_found", "待发送附件文件不存在")
        store_dir = self.data_dir or Path(getattr(self.store, "path", ".")).resolve().parent
        for base in (self.files_root, store_dir / "files"):
            resolved = (base / candidate).resolve()
            if resolved.is_relative_to(base.resolve()) and resolved.is_file():
                return resolved
        raise AgentError("not_found", "待发送附件文件不存在")

    async def _poll_send_task(self, binding, sender, task_id, task, observe, *, timeout_s=None):
        deadline = time.monotonic() + (timeout_s if timeout_s is not None else binding.send_poll_timeout_s)
        delay = binding.send_poll_interval_s
        ceiling = max(delay, 0.5)
        if task is not None:
            result = observe(task)
            if result is not None:
                return result
        while True:
            started = time.monotonic()
            remaining = deadline - started
            if remaining <= 0:
                break
            try:
                task = await sender.get_send_task(task_id, wait_ms=min(int(remaining * 1000), 5000))
            except SourceError as exc:
                raise _to_agent_error(exc) from None
            elapsed = time.monotonic() - started
            result = observe(task)
            if result is not None:
                return result
            # 旧服务忽略 wait_ms，只有立即返回未完成状态时才需要退避。
            if elapsed < 0.1 and (remaining := deadline - time.monotonic()) > 0:
                await asyncio.sleep(min(delay, remaining))
                delay = min(delay * 2, ceiling)
        raise AgentError("timeout", "微信发送任务确认超时，请通过状态查询核实", retryable=True)

    def _resolve_quote_ref(self, binding, place_id: str, server_id: str) -> dict:
        with storage():
            row = self.store.db.execute(
                "SELECT message_id FROM wechat_message_refs WHERE account=? AND place=? AND server_id=?",
                (binding.account, place_id, server_id),
            ).fetchone()
        return {"messageId": row[0], "serverId": server_id} if row else {}

    async def _find_quote(self, binding, place, server_id):
        cached = self._resolve_quote_ref(binding, place, server_id)
        if cached:
            return cached
        try:
            rows = await self.source.list_messages(binding.account, place, limit=100)
        except SourceError as exc:
            log.debug("微信引用反查失败 %s", exc.code)
            return {}
        for row in rows:
            if (row.get("conversationId") == place and row.get("accountId", binding.account) == binding.account
                    and str((row.get("sourceIds") or {}).get("serverId")) == server_id and not is_recall(row)):
                self.remember_message_ref(binding.account, place, row)
                return self._resolve_quote_ref(binding, place, server_id)
        return {}

    async def _explicit_quote(self, binding, place, reply):
        message_id = reply if isinstance(reply, str) else reply.messageId
        server_id = None if isinstance(reply, str) else reply.serverId
        if not message_id:
            message_id = (await self._find_quote(binding, place, server_id)).get("messageId")
            if not message_id:
                raise AgentError("invalid_request", "当前账号和会话未登记此 serverId，请提供原消息 messageId")
        with storage():
            row = self.store.db.execute(
                "SELECT server_id FROM wechat_message_refs WHERE account=? AND place=? AND message_id=?",
                (binding.account, place, message_id)).fetchone()
        if row:
            actual = row[0]
        else:
            # 原库查询找到的历史消息可能从未进入实时收件箱。
            try:
                message = await self.source.message(binding.account, message_id)
            except SourceError as exc:
                raise AgentError("invalid_request", f"无法查到要引用的微信原消息（{exc.code}）") from None
            if (not isinstance(message, dict) or message.get("id") != message_id
                    or message.get("accountId") != binding.account or message.get("conversationId") != place):
                raise AgentError("invalid_request", "引用的微信消息与当前账号或会话不匹配")
            if is_recall(message):
                raise AgentError("invalid_request", "引用的微信消息已撤回")
            ids = message.get("sourceIds")
            raw_id = ids.get("serverId") if isinstance(ids, dict) else None
            actual = str(raw_id).strip() if type(raw_id) in (str, int) else ""
            if not actual or actual == "0":
                raise AgentError("invalid_request", "引用的微信原消息缺少 serverId")
            self.remember_message_ref(binding.account, place, message)
        if server_id and server_id != actual:
            raise AgentError("invalid_request", "引用的 messageId 与 serverId 不匹配")
        if self._recall(binding.account, place, message_id, actual):
            raise AgentError("invalid_request", "引用的微信消息已撤回")
        return {"messageId": message_id, "serverId": actual}

    def _load_send_plan(self, channel_id, snd_id, request_hash=None):
        with storage():
            row = self.store.db.execute(
                "SELECT place_id, parts, request_hash FROM wechat_send_plans WHERE channel_id=? AND snd_id=?",
                (channel_id, snd_id),
            ).fetchone()
        if row and request_hash and row[2] and row[2] != request_hash:
            raise AgentError("duplicate", "同一发送编号已用于不同内容")
        return (row[0], json.loads(row[1])) if row else None

    def _save_send_plan(self, channel_id, snd_id, place_id, parts, request_hash=None):
        accepted = [part for part in parts if part["state"] == "accepted"]
        current = next((part for part in parts if part["state"] != "accepted"), None)
        message_id = accepted[-1]["message_id"] if accepted else None
        sent_at = None
        if current is None:
            state = "sent"
            sent_at = datetime.now(timezone.utc).isoformat()
        elif current["state"] == "needs_review":
            state = "needs_review"
        elif current["state"] == "failed":
            previous = self._get_send_row(channel_id, snd_id)
            state = "partial_failed" if accepted or (previous and previous[3]) else "failed"
        else:
            state = "submitting_parts"
            if current["job_id"] and current is parts[-1]:
                state += "_last"
        task_id = current["job_id"] if current else parts[-1]["job_id"]
        with storage(), self.store.db:
            self.store.db.execute("BEGIN")
            self.store.db.execute(
                "INSERT INTO wechat_send_plans(channel_id,snd_id,place_id,parts,request_hash) VALUES(?,?,?,?,?) "
                "ON CONFLICT(channel_id, snd_id) DO UPDATE SET parts=excluded.parts",
                (channel_id, snd_id, place_id, json.dumps(parts, ensure_ascii=False), request_hash),
            )
            self._save_send_row(channel_id, snd_id, place_id, task_id, state, message_id, sent_at)

    def _build_send_plan(self, channel_id, body):
        prefix = f"{channel_id}:{body.snd_id}"
        parts = []
        text_count = file_count = sticker_count = 0
        for kind, items in groupby(body.content, key=lambda item: item.type):
            if kind == "text":
                texts = [item.text for item in items if (item.text or "").strip()]
                if len(texts) > 1:
                    inline = getattr(body.mentions, "positions", None) and text_count == 0
                    texts = [text if inline and i == 0 else text.strip() for i, text in enumerate(texts)]
                if len(texts) > MAX_TEXT_BUBBLES:
                    tail = MAX_TEXT_BUBBLES - 1
                    texts[tail:] = ["\n".join(texts[tail:])]
                for text in texts:
                    for chunk in text_chunks(text, TEXT_LIMIT):
                        part = {"kind": "text", "text": chunk, "idempotency_key": f"{prefix}:part:{text_count}"}
                        if parts and parts[-1]["kind"] == "image":
                            part["quote_image"] = True
                        if parts and parts[-1]["kind"] == "text":
                            parts[-1]["delay_after"] = True
                        parts.append(part)
                        text_count += 1
                continue
            for item in items:
                if kind in CARD_TYPES:
                    data = getattr(item, kind).model_dump(exclude_none=True)
                    if kind == "music":
                        try:
                            data = WeChatMusicCard.model_validate(data).model_dump(exclude_none=True)
                        except ValidationError as exc:
                            field = exc.errors()[0]["loc"][0]
                            raise AgentError("invalid_request", f"微信音乐卡片字段无效：{field}") from exc
                    parts.append({"kind": kind, "payload": {to_camel(kind): {to_camel(k): v for k, v in data.items()}},
                                  "idempotency_key": f"{prefix}:{kind}:{len(parts)}"})
                elif kind == "sticker":
                    parts.append({"kind": "sticker", "payload": self._sticker_payload(item),
                                  "idempotency_key": f"{prefix}:sticker:{sticker_count}"})
                    sticker_count += 1
                else:
                    path = self._resolve_send_file(item.path)
                    mime = (item.mime or "application/octet-stream").strip()
                    part = {"kind": "file", "path": str(path), "filename": item.name or path.name,
                            "media_type": mime, "idempotency_key": f"{prefix}:file:{file_count}"}
                    if mime.startswith("image/") and not item.as_file:
                        _check_image_size(path)
                        part["kind"] = "image"
                        if item.image_quality is not None:
                            part["image_quality"] = item.image_quality
                    elif mime.startswith("video/") and not item.as_file:
                        part["kind"] = "video"
                        part["options"] = item.model_dump(include={"video_quality", "play_seconds"}, exclude_none=True)
                        if item.thumbnail_path:
                            part["options"]["thumbnail_path"] = str(self._resolve_send_file(item.thumbnail_path))
                    elif item.as_voice and not item.as_file:
                        part["kind"] = "voice"
                        part["options"] = item.model_dump(include={"duration_ms"}, exclude_none=True)
                    if part["kind"] in ("image", "video") and (body.as_group or item.as_group):
                        part["group"] = True
                    parts.append(part)
                    file_count += 1
        parts = self._media_batches(parts, prefix)
        if not parts:
            raise AgentError("invalid_request", "发送正文不能为空")
        if text_count == 1:
            text_part = next(part for part in parts if part["kind"] == "text")
            text_part["idempotency_key"] = prefix if len(parts) == 1 else f"{prefix}:text"
        return [dict(part, job_id=None, state="unsubmitted") for part in parts]

    @staticmethod
    def _media_batches(parts, prefix):
        result = []
        for grouped, run in groupby(parts, key=lambda p: p.pop("group", False)):
            run = list(run)
            if not grouped or not 2 <= len(run) <= 99:
                result.extend(run)
                continue
            items = []
            for part in run:
                item = {"kind": part["kind"], "path": part["path"]}
                if part.get("image_quality"):
                    item["imageQuality"] = part["image_quality"]
                item.update({to_camel(k): v for k, v in part.get("options", {}).items()})
                items.append(item)
            result.append({"kind": "media_batch", "idempotency_key": f"{prefix}:batch:{len(result)}",
                           "payload": {"mediaBatch": {"asSet": len(items) >= 3, "items": items}}})
        return result

    def _sticker_payload(self, part):
        if part.source is not None:
            return {"source": part.source.model_dump()}
        if part.sticker_id is not None:
            raise AgentError("invalid_request", "核心须先解析目录表情")
        path = self._resolve_send_file(part.path or part.local_path)
        payload = {"path": str(path), "filename": part.name or path.name}
        if part.mime:
            payload["mediaType"] = part.mime
        return payload

    def _drop_part_quote(self, channel_id, snd_id, place_id, parts, part):
        part.update(quote=None, idempotency_key=part["idempotency_key"].removesuffix(":quote") + ":noquote",
                    job_id=None, state="unsubmitted")
        self._save_send_plan(channel_id, snd_id, place_id, parts)

    def _observe_send_part(self, channel_id, snd_id, index, task, *, polling=False):
        place_id, parts = self._load_send_plan(channel_id, snd_id)
        part = parts[index]
        if part["job_id"] != str(task["id"]) or part["state"] in ("accepted", "failed", "needs_review"):
            return True  # Another request already advanced this part.
        state = str(task.get("state") or "queued")
        error = self._terminal_task_error(task)
        if state in ACCEPTED_TASK_STATES:
            part.update(state="accepted", message_id=_receipt_message_id(task), server_id=_receipt_server_id(task))
            original = _receipt_id(task, "messageId", ("messageId", "id"))
            if original and part["server_id"]:
                self.remember_message_ref(self.bindings[channel_id][0].account, place_id,
                    {"id": original, "sourceIds": {"serverId": part["server_id"]}})
        elif state in FAILED_TASK_STATES and error is not None and not error.error.retryable:
            failure = _failure_code(task.get("failure")) or state
            if (part.get("quote_image") and part.get("quote") and isinstance(error, ConfirmedNotSent)
                    and failure == "unsupported_quote_type"):
                log.warning("微信引用图片发送未通过，自动退回普通文字发送")
                self._drop_part_quote(channel_id, snd_id, place_id, parts, part)
                return True
            if part.get("quote") and not part.get("quote_image") and isinstance(error, ConfirmedNotSent):
                error = ConfirmedNotSent(f"微信拒绝指定引用（{failure}），未发送普通文字")
            part.update(state="failed", failure=failure, error=error.error.model_dump(mode="json", exclude_none=True),
                        confirmed_not_sent=isinstance(error, ConfirmedNotSent))
        else:
            pending = "uncertain" if state in FAILED_TASK_STATES else state
            if part["state"] != pending:
                part["state"] = pending
                self._save_send_plan(channel_id, snd_id, place_id, parts)
            if state == "needs_review":
                raise self._pending_plan_error(channel_id, snd_id)
            if polling and error is not None:
                raise error
            return None
        self._save_send_plan(channel_id, snd_id, place_id, parts)
        return True

    async def _create_send_part(self, place_id, binding, sender, part):
        if part["kind"] == "sticker":
            return await sender.create_sticker_send_task(
                binding.account, place_id, idempotency_key=part["idempotency_key"], source=part["payload"])
        if "payload" in part:
            return await sender.create_native_task(binding.account, place_id, part["kind"], part["payload"],
                                                   part["idempotency_key"])
        if part["kind"] != "text":
            return await sender.create_file_send_task(
                binding.account, place_id, kind=part["kind"], path=part["path"], filename=part["filename"],
                media_type=part["media_type"], idempotency_key=part["idempotency_key"],
                image_quality=part.get("image_quality"), **part.get("options", {}),
            )
        return await sender.create_send_task(binding.account, place_id, part["text"],
                                             idempotency_key=part["idempotency_key"], quote=part.get("quote"),
                                             mentions=part.get("mentions"))

    def _partial_error(self, channel_id, snd_id):
        plan = self._load_send_plan(channel_id, snd_id)
        if plan:
            labels = {"text": "文字", "image": "图片", "file": "文件", "sticker": "表情"}
            for index, part in enumerate(plan[1]):
                if index and part["state"] == "failed":
                    label = labels.get(part["kind"], part["kind"])
                    reason = part.get("failure") or part["error"]["message"]
                    details = PartialSend(accepted_parts=index, failed_kind=part["kind"],
                        confirmed_not_sent=part.get("confirmed_not_sent", False),
                        file_index=sum(len(p["payload"]["mediaBatch"]["items"]) if p["kind"] == "media_batch"
                                       else int(p["kind"] in ("image", "file", "video", "voice"))
                                       for p in plan[1][:index])
                        if part["kind"] in ("file", "image", "video", "voice") else None)
                    outcome = "确认未发送" if details.confirmed_not_sent else "发送失败"
                    return PartialSendError(f"{PARTIAL_FAILURE}。前 {index} 段已发送，请勿重发已发文字或附件。"
                                            f"第 {index + 1} 段（{label}）{outcome}（{reason}）", details)
        return AgentError("duplicate", PARTIAL_FAILURE)

    def _pending_plan_error(self, channel_id, snd_id):
        row = self._get_send_row(channel_id, snd_id)
        if row[2] in ("needs_review", "review_overdue"):
            plan = self._load_send_plan(channel_id, snd_id)
            count = sum(p["state"] == "accepted" for p in plan[1]) if plan else 0
            return AgentError("duplicate", REVIEW_REQUIRED + (f"（前 {count} 段已受理）" if count else ""))
        return AgentError("unavailable", PARTIAL_PENDING if row[3] else SEND_PENDING, retryable=True)

    async def _run_send_plan(self, channel_id, snd_id, binding, sender):
        while True:
            place_id, parts = self._load_send_plan(channel_id, snd_id)
            index = next((idx for idx, part in enumerate(parts) if part["state"] != "accepted"), None)
            if index is None:
                return AdapterSent(channel_message_id=parts[-1]["message_id"])
            part = parts[index]
            if part["state"] == "needs_review":
                raise self._pending_plan_error(channel_id, snd_id)
            if part["state"] == "failed":
                if index or self._get_send_row(channel_id, snd_id)[3]:
                    raise self._partial_error(channel_id, snd_id)
                if part.get("confirmed_not_sent"):
                    raise ConfirmedNotSent(part["error"]["message"])
                raise AgentError(**part["error"])
            task = None
            if not part["job_id"]:
                first_submission = part["state"] == "unsubmitted"
                if first_submission:
                    if part.get("quote_image") and "quote" not in part:
                        server_id = parts[index - 1].get("server_id")
                        if server_id:
                            ref = await self._find_quote(binding, place_id, server_id)
                            if ref:
                                part["quote"] = ref
                                part["idempotency_key"] += ":quote"
                    part["state"] = "submitting"
                    self._save_send_plan(channel_id, snd_id, place_id, parts)
                try:
                    task = await self._create_send_part(place_id, binding, sender, part)
                except SourceError as exc:
                    unsupported_quote = (exc.code == "unsupported_quote_type" or
                        (exc.code == "unsupported_capability" and exc.details.get("kind") == "quote"))
                    if (first_submission and part.get("quote_image") and part.get("quote")
                            and exc.status in (400, 422) and unsupported_quote):
                        self._drop_part_quote(channel_id, snd_id, place_id, parts, part)
                        continue
                    if not first_submission or exc.status == 409 or exc.code == "idempotency_conflict":
                        # A lost create response may have left a job upstream under this key.
                        raise self._pending_plan_error(channel_id, snd_id) from None
                    error = _to_agent_error(exc)
                    if part.get("quote") and not part.get("quote_image") and exc.status in (400, 404, 422):
                        error = AgentError("invalid_request", f"微信拒绝指定引用（{exc.code}），未发送普通文字")
                    if error.error.retryable:
                        raise (self._pending_plan_error(channel_id, snd_id) if index else error) from None
                    part.update(state="failed", failure=_failure_code(exc.code) or error.error.code,
                                error=error.error.model_dump(mode="json", exclude_none=True),
                                confirmed_not_sent=isinstance(error, ConfirmedNotSent))
                    self._save_send_plan(channel_id, snd_id, place_id, parts)
                    continue
                if not isinstance(task, dict) or not task.get("id"):
                    raise self._pending_plan_error(channel_id, snd_id)
                part.update(job_id=str(task["id"]), state="queued")
                self._save_send_plan(channel_id, snd_id, place_id, parts)
            timeout_s = binding.send_poll_timeout_s
            if part["kind"] != "text" and "send_poll_timeout_s" not in binding.model_fields_set:
                timeout_s = MEDIA_POLL_TIMEOUT_S
            try:
                await self._poll_send_task(binding, sender, part["job_id"], task,
                    lambda observed: self._observe_send_part(channel_id, snd_id, index, observed, polling=True),
                    timeout_s=timeout_s)
            except AgentError as exc:
                if index or not exc.error.retryable:
                    raise self._pending_plan_error(channel_id, snd_id) from None
                raise
            if part.get("delay_after") and binding.multi_bubble_delay_s > 0:
                updated = self._load_send_plan(channel_id, snd_id)[1][index]
                if updated["state"] == "accepted":
                    await asyncio.sleep(binding.multi_bubble_delay_s)

    def _schedule_send_continuation(self, channel_id, snd_id):
        key = (channel_id, snd_id)
        active = self.send_continuations.get(key)
        if active and not active.done():
            return
        plan = self._load_send_plan(channel_id, snd_id)
        if not plan or not self.can_send(channel_id):
            return
        place_id, parts = plan
        binding, _ = self.bindings[channel_id]
        if not binding.send_allow_all and place_id not in binding.send_allowlist:
            return
        if not binding.allow_send_files and any(
            part["state"] != "accepted" and part["kind"] != "text"
            and not (part["kind"] == "sticker" and "source" in part["payload"]) for part in parts
        ):
            return
        current = next((part for part in parts if part["state"] != "accepted"), None)
        if not current or current["state"] in ("failed", "needs_review"):
            return

        async def resume():
            async with self.send_locks.setdefault(key, Lock()):
                try:
                    await self._run_send_plan(channel_id, snd_id, binding, self.senders[channel_id])
                except AgentError:
                    pass  # The persisted plan is available for the next status query.

        def finished(task):
            if self.send_continuations.get(key) is task:
                self.send_continuations.pop(key)
            if not task.cancelled() and (error := task.exception()) is not None:
                log.warning("微信后台发送暂未完成（cause=%s）", type(error).__name__)

        task = self.send_continuations[key] = create_task(resume())
        task.add_done_callback(finished)

    async def stop_send_continuations(self):
        tasks = list(self.send_continuations.values())
        for task in tasks:
            task.cancel()
        await gather(*tasks, return_exceptions=True)

    async def send(self, channel_id: str, body: AdapterSend) -> AdapterSent:
        async with self.send_locks.setdefault((channel_id, body.snd_id), Lock()):
            try:
                return await self._send(channel_id, body)
            except (AgentError, CancelledError) as exc:
                if isinstance(exc, CancelledError) or (exc.error.retryable and self.last_health is not None):
                    plan = self._load_send_plan(channel_id, body.snd_id)
                    if plan and any(part["state"] == "unsubmitted" for part in plan[1][1:]):
                        self._schedule_send_continuation(channel_id, body.snd_id)
                raise

    async def _send(self, channel_id: str, body: AdapterSend) -> AdapterSent:
        canonical = json.dumps(body.model_dump(mode="json", exclude_none=True), sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        existing = self._get_send_row(channel_id, body.snd_id)
        plan = self._load_send_plan(channel_id, body.snd_id, digest)
        if existing:
            place, job_id, state, message_id, _ = existing
            if place != body.place_id:
                raise AgentError("duplicate", "同一发送编号已被用于另一个目标会话")
            if state == "sent":
                return AdapterSent(channel_message_id=message_id)
            if state in ("needs_review", "review_overdue"):
                raise self._pending_plan_error(channel_id, body.snd_id)
            if state == "partial_failed":
                raise self._partial_error(channel_id, body.snd_id)
            if not plan and state in FAILED_TASK_STATES:
                raise ConfirmedNotSent("该发送编号先前已确认未发送")
        binding, _ = self.bindings[channel_id]
        try:
            await self.ensure_health()
            if not self.can_send(channel_id):
                raise AgentError("forbidden", "微信渠道只收不发（read_only），未开启发送能力")
            if not binding.send_allow_all and body.place_id not in binding.send_allowlist:
                raise AgentError("forbidden", f"目标会话 {body.place_id} 不在微信发送白名单中")
            if not binding.allow_send_files and any(
                item.type == "file" or (item.type == "sticker" and item.source is None) for item in body.content
            ):
                raise AgentError("forbidden", "微信渠道当前未启用本机附件发送")
        except AgentError:
            if existing:
                # A change in permissions cannot tell us whether the previous submission succeeded.
                raise self._pending_plan_error(channel_id, body.snd_id) from None
            raise
        sender = self.senders[channel_id]
        if not plan:
            if existing:
                # Older single-text tasks predate persisted plans. Never invent new part keys for them.
                if (body.reply_to or body.mentions or state in MULTIPART_STATES
                        or any(item.type != "text" for item in body.content)):
                    raise self._pending_plan_error(channel_id, body.snd_id)
                parts = [{"kind": "text", "text": "\n".join(item.text or "" for item in body.content),
                          "idempotency_key": f"{channel_id}:{body.snd_id}", "job_id": job_id, "state": "submitting"}]
            else:
                account = self.accounts[binding.account]
                issue = account_health_issue(account)
                if issue:
                    raise _rejection(issue) or ConfirmedNotSent("微信账号离线，未提交发送任务")
                parts = self._build_send_plan(channel_id, body)
                context = "group" if body.place_id.endswith("@chatroom") else "direct"
                if any(not supports(account, part["kind"], context) for part in parts):
                    raise AgentError("invalid_request", "微信账号在此会话不支持该发送类型")
                if body.reply_to or body.mentions:
                    first = next((part for part in parts if part["kind"] == "text"), None)
                    if first is None:
                        raise AgentError("invalid_request", "引用或 @ 需要一段非空文字")
                    if body.mentions:
                        if context != "group" or not supports(account, "mention", context):
                            raise AgentError("invalid_request", "该微信会话不支持群内 @ 成员")
                        first["mentions"] = ({"userIds": list(dict.fromkeys(body.mentions))}
                                             if isinstance(body.mentions, list)
                                             else body.mentions.model_dump(by_alias=True, exclude_none=True))
                        if positions := first["mentions"].get("positions"):
                            first["mentions"]["positions"] = [
                                {to_camel(k): v for k, v in pos.items()} if isinstance(pos, dict) else pos
                                for pos in positions]
                    if body.reply_to:
                        if not supports(account, "quote", context):
                            raise AgentError("invalid_request", "该微信会话不支持引用消息")
                        first.pop("quote_image", None)
                        first["quote"] = await self._explicit_quote(binding, body.place_id, body.reply_to)
                if not supports(account, "quote", context):
                    for part in parts:
                        part.pop("quote_image", None)
            self._save_send_plan(channel_id, body.snd_id, body.place_id, parts, digest)
        return await self._run_send_plan(channel_id, body.snd_id, binding, sender)

    def confirmed_not_sent(self, channel_id, snd_id):
        row = self._get_send_row(channel_id, snd_id)
        return bool(row and row[2] in FAILED_TASK_STATES)

    def _observe_legacy_task(self, channel_id, snd_id, row, task):
        # Pre-plan rows contain only a task ID. A non-final part cannot confirm the whole send.
        place, job_id, previous, message_id, _ = row
        state = task.get("state")
        if state == "needs_review":
            self._save_send_row(channel_id, snd_id, place, job_id, state)
        elif state in FAILED_TASK_STATES:
            error = self._terminal_task_error(task)
            if error.error.retryable:
                raise error
            self._save_send_row(channel_id, snd_id, place, job_id, "partial_failed" if message_id else "failed")
        elif state in ACCEPTED_TASK_STATES:
            if previous in MULTIPART_STATES and not previous.endswith("_last"):
                self._save_send_row(channel_id, snd_id, place, job_id, previous, _receipt_message_id(task))
            else:
                self._save_send_row(channel_id, snd_id, place, job_id, "sent", _receipt_message_id(task),
                                    datetime.now(timezone.utc).isoformat())

    def _terminal_status(self, channel_id, snd_id, row):
        state = row[2]
        if state == "sent":
            return SendStatus(state="sent", channel_message_id=row[3])
        if state in FAILED_TASK_STATES:
            return SendStatus(state="not_seen")
        if state == "partial_failed":
            raise self._partial_error(channel_id, snd_id)
        if state in ("needs_review", "review_overdue"):
            raise self._pending_plan_error(channel_id, snd_id)

    async def send_status(self, channel_id: str, snd_id: str) -> SendStatus:
        row = self._get_send_row(channel_id, snd_id)
        if row and (result := self._terminal_status(channel_id, snd_id, row)):
            return result
        if not row and not self.bindings[channel_id][0].allow_send:
            return SendStatus(state="not_seen")
        await self.ensure_health()
        row = self._get_send_row(channel_id, snd_id)
        if row and (result := self._terminal_status(channel_id, snd_id, row)):
            return result
        if not self.can_send(channel_id):
            raise AgentError("unavailable", "微信发送通道暂不可用，无法核实回执", retryable=True)
        if not row:
            return SendStatus(state="not_seen")

        plan = self._load_send_plan(channel_id, snd_id)
        job_id = row[1]
        if plan:
            # The ledger can still point to the preceding accepted part while the next POST is in flight.
            index = next((i for i, part in enumerate(plan[1]) if part["state"] != "accepted"), None)
            job_id = plan[1][index]["job_id"] if index is not None else None
        if job_id:
            try:
                task = await self.senders[channel_id].get_send_task(job_id)
            except SourceError as exc:
                raise _to_agent_error(exc) from None
            if plan:
                self._observe_send_part(channel_id, snd_id, index, task)
            elif self._get_send_row(channel_id, snd_id) == row:
                self._observe_legacy_task(channel_id, snd_id, row, task)
        row = self._get_send_row(channel_id, snd_id)
        if result := self._terminal_status(channel_id, snd_id, row):
            return result
        if plan:
            _, parts = self._load_send_plan(channel_id, snd_id)
            current = next(part for part in parts if part["state"] != "accepted")
            if not current["job_id"]:
                self._schedule_send_continuation(channel_id, snd_id)
        raise self._pending_plan_error(channel_id, snd_id)

    # 健康 -------------------------------------------------------------
    def health(self, channel_id):
        try:
            with storage():
                base = kit_health(self.store, channel_id)
                row = self.store.db.execute(
                    "SELECT MAX(sent_at) FROM wechat_sends WHERE channel_id=? AND state='sent' AND sent_at IS NOT NULL",
                    (channel_id,),
                ).fetchone()
        except StorageError:
            # 本地库读不了时如实报不健康，而不是让健康接口报 500。
            return Health(ok=False)
        binding, _ = self.bindings[channel_id]
        fresh = self.last_ok is not None and time.monotonic() - self.last_ok < self.config.health_stale_s
        send_ready = True if not binding.allow_send else self.can_send(channel_id)
        ok = (self.source.has_token and fresh and self.last_error is None
              and self.accounts.get(binding.account, {}).get("collectionState") in HEALTHY_STATES
              and not account_health_issue(self.accounts.get(binding.account, {})) and send_ready)
        last_sent_at = datetime.fromisoformat(row[0]) if row and row[0] else None
        return Health(ok=ok, last_received_at=base.last_received_at, last_sent_at=last_sent_at)

    def diagnostics(self, channel_id):
        """给人看的补充状态：跳过计数、最后一次跳过、最后错误。核心的 Health 模型不允许多余字段，单独给出。"""
        try:
            skipped, last = self.skipped_count(), self.last_skipped()
            with storage():
                reviews = self.store.db.execute(
                    "SELECT snd_id FROM wechat_sends WHERE channel_id=? AND state IN ('needs_review','review_overdue') "
                    "ORDER BY rowid LIMIT 100", (channel_id,)).fetchall()
        except StorageError as exc:
            skipped, last, reviews = None, {"error": exc.code}, []
        binding, _ = self.bindings[channel_id]
        return {"channel": channel_id, "ok": self.health(channel_id).ok,
                "account_state": self.accounts.get(binding.account, {}).get("collectionState"), "send_ready": self.can_send(channel_id),
                "last_error": self.last_error or account_health_issue(self.accounts.get(binding.account, {})),
                "skipped_events": skipped, "last_skipped": last, "needs_review_ids": [row[0] for row in reviews]}
