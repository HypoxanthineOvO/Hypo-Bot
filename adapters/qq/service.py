"""从 Hypo-QQ 读事件，转成原始事件交给核心。

每页待送事件和读取游标写入 adapter.db 的同一个事务。重读的消息按原始消息 id
去重；核心没确认的事件留在 pending 里重送。
"""
import asyncio
import json
import sqlite3
import time
from pathlib import Path
from adapters.kit import EventPusher, health as kit_health
from adapters.kit.media import MEDIA_KINDS, STATUS_TEXT
from hypo_agent.schema import AgentError, Health, Sender
from .attachments import fetch_attachments
from .mapping import attachment_name, content_digest, message_media, parse_timestamp, to_raw_event
from .source import SourceError, log, path_id

HEALTHY_STATES = {"live", "catchup", "initial_import"}


def advancing_cursor(current, following):
    if following is None or str(following) in ("", str(current)):
        return False
    current, following = str(current), str(following)
    return not (current.isdecimal() and following.isdecimal()) or int(following) > int(current)


class Directory:
    """Publish a directory snapshot only after all its pages have been read."""
    def __init__(self, source, refresh_s=300.0):
        self.source, self.refresh_s = source, refresh_s
        self.cache, self.retry_at = {}, {}

    async def _load(self, account, kind, conversation=None):
        key = account, kind, conversation
        if time.monotonic() < self.retry_at.get(key, 0):
            return self.cache.get(key, {})
        for attempt in range(2):
            try:
                resource = f"conversations/{path_id(conversation)}/members" if conversation else kind
                path = f"/v1/accounts/{path_id(account)}/{resource}"
                snapshot = {}
                async for items in self.source.pages(path):
                    for item in items:
                        ids = {str(item[f]) for f in ("id", "sourceId") if item.get(f)}
                        if item.get("deleted"):
                            continue
                        if kind == "conversations":
                            value = (item.get("title"), item.get("kind"))
                        else:
                            value = next((v.strip() for v in (item.get("remark"), item.get("displayName"))
                                          if isinstance(v, str) and v.strip() and v.strip() not in ids), None)
                        if value:
                            snapshot.update(dict.fromkeys(ids, value))
                self.cache[key] = snapshot
                self.retry_at[key] = time.monotonic() + self.refresh_s
                return snapshot
            except Exception as exc:
                code = getattr(exc, "code", None) or type(exc).__name__
                if not attempt and code == "INVALID_CURSOR":
                    continue
                self.retry_at[key] = time.monotonic() + 60
                log.warning("读取%s失败：%s", kind, code)
                return self.cache.get(key, {})

    async def title_and_kind(self, account, conversation):
        return (await self._load(account, "conversations")).get(conversation, (None, None))

    async def name(self, account, conversation, sender, place_kind):
        if not sender:
            return None
        contact = (await self._load(account, "contacts")).get(sender)
        if contact or place_kind != "group":
            return contact
        return (await self._load(account, "members", conversation)).get(sender)


def _inner_key(account, message, inner):
    generation = (message.get("metadata") or {}).get("generation")
    if generation and inner and str(inner) != "0":
        return json.dumps(["inner", account, message["conversationId"], generation, str(inner)])
    return None


class QQAdapter:
    def __init__(self, config, channels, store, source, core_http, core_url, *, data_dir=None):
        self.config, self.store, self.source = config, store, source
        self.channels = {c.id: c for c in channels}
        store_dir = Path(data_dir).resolve() if data_dir is not None else Path(store.path).resolve().parent
        self.files_root = store_dir.parent / "files"
        self.bindings = {binding.channel_id: binding for binding in config.channels}
        self.routes = {}
        for binding in config.channels:
            if binding.channel_id not in self.channels:
                raise ValueError(f"channels.yaml 里没有 {binding.channel_id}")
            self.routes[binding.account] = (binding, self.channels[binding.channel_id])
        self.pusher = EventPusher(store, core_http, core_url, config.push_batch_size)
        self.directory = Directory(source)
        self.last_ok = None
        self.last_error = None
        self.account_states = {}
        self.push_errors = {}
        store.db.execute("CREATE TABLE IF NOT EXISTS qq_state(key TEXT PRIMARY KEY, value TEXT NOT NULL)")

    # 游标 -------------------------------------------------------------
    def cursor(self):
        row = self.store.db.execute("SELECT value FROM qq_state WHERE key='cursor'").fetchone()
        return row[0] if row else None

    def set_cursor(self, value):
        self.store.db.execute("INSERT INTO qq_state VALUES('cursor',?) "
                              "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(value),))

    def reset_cursor(self):
        self.store.db.execute("DELETE FROM qq_state WHERE key='cursor'")

    async def baseline(self):
        """首次启动且 start_from=latest：跳过已有日志，只记位置，不送历史。"""
        cursor = "0"
        seen = {cursor}
        while True:
            page = await self.source.events(cursor, 1000)
            following = page.get("nextCursor")
            progress = advancing_cursor(cursor, following) and str(following) not in seen
            if progress:
                cursor = str(following)
                seen.add(cursor)
            if not page.get("hasMore"):
                break
            if not progress:
                raise SourceError("invalid_cursor", "QQ 历史页游标未前进")
        self.set_cursor(cursor)
        log.info("QQ 适配器首次启动，从事件游标 %s 之后开始读", cursor)

    # 收事件 -----------------------------------------------------------
    def seen(self, channel_id, dedup_key):
        return self.store.db.execute("SELECT 1 FROM pending WHERE channel=? AND dedup_key=?",
                                     (channel_id, dedup_key)).fetchone() is not None

    async def fetch_attachments(self, channel_id, message_id, *, account=None, filename=None, quiet_stickers=False):
        binding = self.bindings[channel_id]
        if account is not None and account != binding.account:
            raise AgentError("not_found", "该账号与消息渠道不匹配")
        return await fetch_attachments(self.source, self.files_root, channel_id, binding.account,
                                       message_id, self.config.attachment_max_bytes,
                                       filename=filename, quiet_stickers=quiet_stickers)

    def _state(self, page, key):
        if key in page:
            return page[key]
        row = self.store.db.execute("SELECT value FROM qq_state WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def _index_page(self, events):
        page = {}
        for event in events:
            try:
                account = event["accountId"]
                if account not in self.routes or event["type"] not in ("message.created", "message.updated"):
                    continue
                message = event["payload"]["message"]
                key = _inner_key(account, message, message["sourceIds"]["innerId"])
                if key and message.get("accountId", account) == account and isinstance(message["id"], str):
                    previous = self._state(page, key)
                    # Mark collisions ambiguous, including across successive pages.
                    page[key] = message["id"] if previous in (None, message["id"]) else ""
            except (KeyError, TypeError, AttributeError):
                continue
        return page

    def _forward_origin(self, event, message):
        origin = event.get("origin", "live")
        if self.config.forward_history or origin == "live":
            return True
        if origin != "catchup":
            return False
        window = self.config.recent_catchup_s
        stamp = event.get("occurredAt") or message.get("timestamp")
        try:
            delay = time.time() - parse_timestamp(stamp).timestamp()
        except (TypeError, ValueError, OverflowError, OSError):
            log.info("跳过 QQ 补收事件：reason=invalid_timestamp delay_s=unknown")
            return False
        if not window:
            reason = "disabled"
        elif delay > window:
            reason = "outside_window"
        elif delay < -60:
            reason = "future_timestamp"
        else:
            reason = None
        if reason:
            log.info("跳过 QQ 补收事件：reason=%s delay_s=%.1f window_s=%d", reason, delay, window)
            return False
        return True

    async def _map_event(self, event, page):
        event_type = event.get("type")
        if event_type not in {"message.created", "message.updated", "message.recalled"}:
            return None
        route = self.routes.get(event.get("accountId"))
        payload = event.get("payload") or {}
        message = payload.get("message")
        if not route or not message or not message.get("id") or not message.get("conversationId"):
            return None
        binding, channel = route
        conversation = str(message["conversationId"])
        if binding.include_places and conversation not in binding.include_places:
            return None
        if conversation in binding.exclude_places:
            return None
        if message.get("accountId", binding.account) != binding.account:
            return None
        message_id = str(message["id"])
        original = f"{channel.id}:{message_id}"
        state_key = json.dumps(["message", binding.account, conversation, message_id])
        previous = self._state(page, state_key)
        updating = event_type == "message.updated"
        recalled = event_type == "message.recalled"
        if previous and event_type == "message.created" and message.get("recallState") != "recalled":
            return None
        if updating:
            revision = event.get("eventId")
            revision_key = json.dumps(["revision", binding.account, revision])
            if not revision or self._state(page, revision_key) or previous == "recalled":
                return None
        if previous is None and (updating or recalled):
            # Pending rows may predate the revision index.
            old = self.store.db.execute("""SELECT json_extract(event,'$.content[0].text') FROM pending
                WHERE channel=? AND dedup_key=? AND json_extract(event,'$.place.id')=?""",
                (channel.id, original, conversation)).fetchone()
            if old:
                previous = content_digest({}, old[0], None)
        if updating and previous is None:
            return None
        if not (previous and (updating or recalled)) and not self._forward_origin(event, message):
            return None
        if conversation.startswith("group:"):
            place_kind = "group"
        elif conversation.startswith("c2c:"):
            place_kind = "direct"
        else:
            place_kind = None
        try:
            title, listed_kind = await self.directory.title_and_kind(binding.account, conversation)
        except Exception as exc:
            log.warning("查会话名录失败：%s", type(exc).__name__)
            title = listed_kind = None
        if place_kind is None:
            if listed_kind not in ("direct", "group"):
                log.warning("跳过会话类型未知的事件 %s", event.get("id"))
                return None
            place_kind = listed_kind
        sender = str(message.get("senderId") or "")
        card = (message.get("metadata") or {}).get("groupCard") if place_kind == "group" else None
        name = None
        if not isinstance(card, str) or card.strip() in ("", sender):
            name = await self.directory.name(binding.account, conversation, sender, place_kind)

        def resolve(inner):
            key = _inner_key(binding.account, message, inner)
            return (self._state(page, key) or None) if key else None

        raw = to_raw_event(binding, channel, message, place_title=title, sender_name=name,
                           place_kind=place_kind, fallback_time=event.get("occurredAt"),
                           recalled=recalled, source_kind=event.get("sourceKind"), resolve_inner=resolve)
        kinds = message_media(message)
        hints = payload.get("attachments")
        digest = content_digest(message, raw.content[0].text, hints)
        if updating:
            page[revision_key] = "1"
            if previous == digest:
                return None
            raw.dedup_key = f"{channel.id}:update:{revision}"
            raw.content[0].text = "[消息更正] " + raw.content[0].text
            raw.passive_system = True
            raw.sender = Sender(account="system", display_name="系统提示")
            raw.from_self = raw.mentions_assistant = raw.mentions_owner = False
            raw.mentions_owner_explicit = None
        if updating or (recalled and previous):
            raw.reply_to = message_id
            if event.get("recordedAt"):
                raw.occurred_at = parse_timestamp(event["recordedAt"])
        if isinstance(hints, list):
            kinds.update(kind for hint in hints if isinstance(hint, dict)
                         and isinstance(kind := hint.get("kind"), str) and kind in MEDIA_KINDS)
        if (updating or not raw.passive_system) and (kinds or hints):
            batch = await self.fetch_attachments(channel.id, message["id"], filename=attachment_name(message),
                                                 quiet_stickers=True)
            raw.content.extend(result.content for result in batch.items if result.content is not None)
            if kinds & {"file", "image", "video"}:
                statuses = [STATUS_TEXT[result.status] for result in batch.items if result.status in STATUS_TEXT]
                if statuses:
                    raw.content[0].text += "\n[" + "；".join(dict.fromkeys(statuses)) + "，可按消息编号补查]"
        if recalled or raw.dedup_key == original + ":recall":
            page[state_key] = "recalled"
        elif updating or previous is None:
            page[state_key] = digest
        return channel.id, raw

    def _commit_page(self, mapped, next_cursor, state):
        # kit 的连接默认自动提交，因此显式开启事务。事务中不等待网络或让出执行权。
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            for channel_id, raw in mapped:
                if not self.seen(channel_id, raw.dedup_key):
                    self.store.enqueue(channel_id, raw)
            self.store.db.executemany("INSERT OR REPLACE INTO qq_state VALUES(?,?)", state.items())
            if next_cursor:
                self.set_cursor(next_cursor)

    async def poll_once(self, *, seen=()):
        """读一页；返回是否还有下一页。"""
        cursor = self.cursor()
        if cursor is None and self.config.start_from == "latest":
            await self.baseline()
            cursor = self.cursor()
        after = cursor if cursor is not None else "0"
        page = await self.source.events(after, self.config.page_limit)
        next_cursor = page.get("nextCursor")
        progress = advancing_cursor(after, next_cursor) and str(next_cursor) not in seen
        mapped = []
        events = page.get("items", [])
        state = self._index_page(events)
        for event in events:
            try:
                result = await self._map_event(event, state)
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
                # 只跳过无法转换的单条事件，不记录正文。
                event_id = event.get("id") if isinstance(event, dict) else None
                log.warning("跳过无法转换的事件 %s：%s", event_id, type(exc).__name__)
                continue
            if result is not None:
                mapped.append(result)
        saved_cursor = next_cursor if progress else (after if cursor is None and not page.get("hasMore") else None)
        self._commit_page(mapped, saved_cursor, state)
        self.last_ok, self.last_error = time.monotonic(), None
        if page.get("hasMore") and not progress:
            raise SourceError("invalid_cursor", "QQ 事件页游标未前进")
        return bool(page.get("hasMore")) and progress

    async def refresh_health(self):
        body = await self.source.health()
        self.account_states = body.get("accounts") or {}

    async def flush(self, *, max_batches=None):
        async def send(channel):
            account = self.bindings[channel.id].account
            try:
                result = await self.pusher.flush(channel.id, channel.token, max_batches=max_batches)
                remaining = self.store.db.execute(
                    "SELECT 1 FROM pending WHERE channel=? AND accepted=0 LIMIT 1", (channel.id,)).fetchone()
                if remaining:
                    self.push_errors.setdefault(account, "unconfirmed")
                elif result.accepted:
                    self.push_errors.pop(account, None)
            except AgentError as exc:
                self.push_errors[account] = exc.error.code
                log.warning("送核心失败（%s），下一轮重送：%s", channel.id, exc.error.code)
            except (sqlite3.Error, OSError) as exc:
                self.push_errors[account] = type(exc).__name__
                log.warning("QQ 适配器推送存储失败：%s", type(exc).__name__)

        await asyncio.gather(*(send(channel) for channel in self.channels.values()
                               if channel.enabled and channel.id in self.bindings))

    async def step(self):
        batch_size = self.pusher.batch_size
        page_batches = (self.config.page_limit + batch_size - 1) // batch_size
        try:
            await self.refresh_health()
            seen = {self.cursor() or "0"}
            while await self.poll_once(seen=seen):
                await self.flush(max_batches=page_batches)
                seen.add(self.cursor())
        except SourceError as exc:
            self.last_error = exc.code
            detail = f" status={exc.status}" if exc.status is not None else ""
            cause = f" ({exc})" if exc.code == "unreachable" and str(exc) else ""
            log.warning("读取 Hypo-QQ 失败：%s%s%s", exc.code, detail, cause)
        except (sqlite3.Error, OSError) as exc:
            self.last_error = type(exc).__name__
            log.warning("QQ 适配器存储失败，下一轮重试：%s", self.last_error)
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

    # 健康 -------------------------------------------------------------
    def health(self, channel_id):
        try:
            base = kit_health(self.store, channel_id)
        except (sqlite3.Error, OSError):
            return Health(ok=False, last_received_at=None, last_sent_at=None)
        account = self.bindings[channel_id].account
        state = self.account_states.get(account) or {}
        tunnel = (state.get("tunnel") or {}).get("state")
        fresh = self.last_ok is not None and time.monotonic() - self.last_ok < self.config.health_stale_s
        ok = (self.source.has_token and fresh and self.last_error is None
              and state.get("state") in HEALTHY_STATES and tunnel in (None, "disabled", "connected")
              and account not in self.push_errors)
        return Health(ok=ok, last_received_at=base.last_received_at, last_sent_at=None)

    async def health_detail(self, channel_id):
        account = self.bindings[channel_id].account
        state = self.account_states.get(account) or {}
        try:
            status = await self.source.get(f"/v1/accounts/{path_id(account)}")
            connection = status.get("status", "unknown")
        except SourceError:
            connection = "unavailable"
        pending, = self.store.db.execute("SELECT count(*) FROM pending WHERE channel=? AND accepted=0",
                                         (channel_id,)).fetchone()
        health = self.health(channel_id)
        return {**health.model_dump(mode="json"), "collection_state": state.get("state"),
                "collection_error": self.last_error or state.get("code"), "node_connection": connection,
                "tunnel_state": (state.get("tunnel") or {}).get("state"),
                "pending_events": pending, "push_error": self.push_errors.get(account)}
