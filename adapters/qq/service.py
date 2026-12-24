"""从 Hypo-QQ 读事件，转成原始事件交给核心。

每页待送事件和读取游标写入 adapter.db 的同一个事务。重读的消息按原始消息 id
去重；核心没确认的事件留在 pending 里重送。
"""
import asyncio
import hashlib
import json
import random
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from adapters.kit import EventPusher, health as kit_health
from adapters.kit.media import MEDIA_KINDS, STATUS_TEXT
from hypo_agent.schema import AgentError, Health, Place, RawContent, RawEvent, Sender
from .attachments import fetch_attachments
from .mapping import attachment_name, content_digest, message_media, parse_timestamp, to_raw_event
from .store import QQState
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
    def __init__(self, config, channels, store, source, core_http, core_url, *, data_dir=None,
                 accounts_refresh_s=(60.0, 120.0), accounts_retry_s=(15.0, 30.0)):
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

        self.state = QQState(store.db)
        self.senders = {}
        self.floors = None
        self.shared = {}
        self.online = set()
        self._accounts = {}
        self._accounts_snapshot = None
        self._accounts_due = 0.0
        self._accounts_refresh_s = accounts_refresh_s
        self._accounts_retry_s = accounts_retry_s
        for owner, binding in self.bindings.items():
            binding.check_role(self.channels[owner].seen_from)
            for primary, groups in binding.suppress_places_when_channel_healthy.items():
                if primary not in self.bindings or self.channels[primary].seen_from != "assistant":
                    raise ValueError("共群兜底需要已绑定的助手渠道")
                target = self.bindings[primary]
                for group in groups:
                    if (not group.startswith("group:") or (owner, group) in self.shared
                            or group in target.exclude_places
                            or target.include_places and group not in target.include_places):
                        raise ValueError("共群需要唯一的助手渠道且在该渠道采集范围内")
                    self.shared[owner, group] = primary

    async def aclose(self):
        await self.source.aclose()
        for sender in self.senders.values():
            await sender.client.aclose()

    # 游标 -------------------------------------------------------------
    def cursor(self):
        row = self.store.db.execute("SELECT value FROM qq_state WHERE key='cursor'").fetchone()
        return row[0] if row else None

    def set_cursor(self, value):
        self.store.db.execute("INSERT INTO qq_state VALUES('cursor',?) "
                              "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(value),))

    def reset_cursor(self):
        self.store.db.execute("DELETE FROM qq_state WHERE key='cursor'")

    async def _latest(self, cursor):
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
        return cursor

    async def baseline(self):
        cursor = self.cursor()
        saved = self.state.baselines()
        missing = {(c, b.account) for c, b in self.bindings.items() if self.channels[c].enabled} - saved.keys()
        # 旧库没有绑定表。保留大号和已入队渠道原有进度，新号只收本次定位以后的消息。
        if cursor is not None and not saved:
            for key in list(missing):
                if self.channels[key[0]].seen_from == "owner" or self.store.db.execute(
                        "SELECT 1 FROM pending WHERE channel=? LIMIT 1", (key[0],)).fetchone():
                    saved[key] = "0"
                    missing.remove(key)
        latest = cursor is None and self.config.start_from == "latest"
        if latest or (cursor is not None and missing):
            floor = await self._latest(cursor or "0")
        else:
            floor = "0"
        saved.update(dict.fromkeys(missing, floor))
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            self.store.db.executemany("INSERT OR IGNORE INTO qq_baselines VALUES(?,?,?)",
                                      [(c, a, value) for (c, a), value in saved.items()])
            if latest:
                self.set_cursor(floor)
        self.floors = saved

    # 收事件 -----------------------------------------------------------
    def _floor(self, channel_id):
        key = channel_id, self.bindings[channel_id].account
        return int((self.floors or {}).get(key, "0"))

    def seen(self, channel_id, dedup_key):
        return self.store.db.execute("SELECT 1 FROM pending WHERE channel=? AND dedup_key=?",
                                     (channel_id, dedup_key)).fetchone() is not None

    async def fetch_attachments(self, channel_id, message_id, *, account=None, filename=None,
                                quiet_stickers=False, skip_asset_ids=None, downloaded_ids=None,
                                raise_list_errors=False, defer_transient=False):
        binding = self.bindings[channel_id]
        if account is not None and account != binding.account:
            raise AgentError("not_found", "该账号与消息渠道不匹配")
        return await fetch_attachments(
            self.source, self.files_root, channel_id, binding.account,
            message_id, self.config.attachment_max_bytes,
            filename=filename, quiet_stickers=quiet_stickers,
            skip_asset_ids=skip_asset_ids, downloaded_ids=downloaded_ids,
            raise_list_errors=raise_list_errors, defer_transient=defer_transient,
        )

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

    async def _map_event(self, event, page, pending_attachments=None):
        event_type = event.get("type")
        if event_type not in {"message.created", "message.updated", "message.recalled"}:
            return None
        route = self.routes.get(event.get("accountId"))
        payload = event.get("payload") or {}
        message = payload.get("message")
        if not route or not message or not message.get("id") or not message.get("conversationId"):
            return None
        binding, channel = route
        if not channel.enabled:
            return None
        conversation = str(message["conversationId"])
        primary = self.shared.get((channel.id, conversation))
        fallback = False
        # 新号基线之前的共群消息只可能由大号补送。
        if primary and int(event["id"]) > self._floor(primary):
            if event.get("origin") == "catchup":
                stamp = parse_timestamp(message.get("timestamp") or event.get("occurredAt")).timestamp()
                fallback = self.state.during_outage(primary, stamp, self.config.fallback_catchup_s)
                if not fallback and not self.config.forward_history:
                    return None
            if primary in self.online and not fallback:
                return None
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
        if not (previous and (updating or recalled)) and not fallback and not self._forward_origin(event, message):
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
        downloaded_ids = []
        if (updating or not raw.passive_system) and (kinds or hints):
            batch = await self.fetch_attachments(channel.id, message["id"], filename=attachment_name(message),
                                                 quiet_stickers=True, downloaded_ids=downloaded_ids)
            raw.content.extend(result.content for result in batch.items if result.content is not None)
            if kinds & {"file", "image", "video", "voice"}:
                statuses = [STATUS_TEXT[result.status] for result in batch.items if result.status in STATUS_TEXT]
                if statuses:
                    raw.content[0].text += "\n[" + "；".join(dict.fromkeys(statuses)) + "，可按消息编号补查]"
            if (pending_attachments is not None and not raw.passive_system and not recalled
                    and raw.dedup_key == original and self.config.attachment_pending_retry_delays_s
                    and any(result.status == "pending" for result in batch.items)):
                now = time.time()
                pending_attachments.append({
                    "channel": channel.id,
                    "account": binding.account,
                    "conversation_id": conversation,
                    "message_id": message_id,
                    "source_id": message_id,
                    "place": raw.place.model_dump_json(),
                    "sender": raw.sender.model_dump_json(),
                    "from_self": int(raw.from_self),
                    "occurred_at": raw.occurred_at.isoformat(),
                    "downloaded_ids": json.dumps(list(dict.fromkeys(downloaded_ids))),
                    "attempts": 0,
                    "next_retry_at": now + self.config.attachment_pending_retry_delays_s[0],
                    "created_at": now,
                })
        if recalled or raw.dedup_key == original + ":recall":
            page[state_key] = "recalled"
        elif updating or previous is None:
            page[state_key] = digest
        return channel.id, raw

    def _is_recalled(self, account, conversation_id, message_id, channel_id):
        state_key = json.dumps(["message", account, conversation_id, message_id])
        row = self.store.db.execute("SELECT value FROM qq_state WHERE key=?", (state_key,)).fetchone()
        if row and row[0] == "recalled":
            return True
        return self.seen(channel_id, f"{channel_id}:{message_id}:recall")

    def _place_allowed(self, channel_id, account, conversation_id):
        channel = self.channels.get(channel_id)
        binding = self.bindings.get(channel_id)
        if not channel or not binding or not channel.enabled or binding.account != account:
            return False
        if binding.include_places and conversation_id not in binding.include_places:
            return False
        if conversation_id in binding.exclude_places:
            return False
        return True

    def _commit_page(self, mapped, next_cursor, state, pending_attachments=()):
        # kit 的连接默认自动提交，因此显式开启事务。事务中不等待网络或让出执行权。
        pending_by_key = {(item["channel"], item["message_id"]): item for item in pending_attachments}
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            for channel_id, raw in mapped:
                if not self.seen(channel_id, raw.dedup_key):
                    self.store.enqueue(channel_id, raw)
                    record = pending_by_key.get((channel_id, raw.dedup_key.removeprefix(f"{channel_id}:")))
                    if record is not None:
                        self.state.upsert_pending_attachment(record)
                elif raw.dedup_key.endswith(":recall"):
                    message_id = raw.dedup_key.removeprefix(f"{channel_id}:").removesuffix(":recall")
                    self.state.delete_pending_attachment(channel_id, message_id)
            for key, value in state.items():
                if value == "recalled":
                    parts = json.loads(key)
                    if len(parts) == 4 and parts[0] == "message":
                        route = self.routes.get(parts[1])
                        if route:
                            self.state.delete_pending_attachment(route[1].id, parts[3])
            self.store.db.executemany("INSERT OR REPLACE INTO qq_state VALUES(?,?)", state.items())
            if next_cursor:
                self.set_cursor(next_cursor)

    async def poll_once(self, *, seen=()):
        """读一页；返回是否还有下一页。"""
        if self.floors is None:
            await self.baseline()
        cursor = self.cursor()
        after = cursor if cursor is not None else "0"
        page = await self.source.events(after, self.config.page_limit)
        next_cursor = page.get("nextCursor")
        progress = advancing_cursor(after, next_cursor) and str(next_cursor) not in seen
        mapped = []
        pending_attachments = []
        events = page.get("items", [])
        state = self._index_page(events)
        for event in events:
            try:
                route = self.routes.get(event.get("accountId"))
                if route and (floor := self._floor(route[1].id)) and int(event["id"]) <= floor:
                    continue
                result = await self._map_event(event, state, pending_attachments)
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
                # 只跳过无法转换的单条事件，不记录正文。
                event_id = event.get("id") if isinstance(event, dict) else None
                log.warning("跳过无法转换的事件 %s：%s", event_id, type(exc).__name__)
                continue
            if result is not None:
                mapped.append(result)
        saved_cursor = next_cursor if progress else (after if cursor is None and not page.get("hasMore") else None)
        self._commit_page(mapped, saved_cursor, state, pending_attachments)
        self.last_ok, self.last_error = time.monotonic(), None
        if page.get("hasMore") and not progress:
            raise SourceError("invalid_cursor", "QQ 事件页游标未前进")
        return bool(page.get("hasMore")) and progress

    async def retry_pending_attachments(self):
        delays = self.config.attachment_pending_retry_delays_s
        if not delays:
            return 0
        rows = self.state.due_pending_attachments(time.time(), self.config.attachment_pending_batch_limit)
        enqueued = 0
        for (channel_id, account, conversation_id, message_id, source_id,
             place_json, sender_json, from_self, _occurred_at, downloaded_ids_json,
             attempts, _next_retry_at, _created_at) in rows:
            if (not self._place_allowed(channel_id, account, conversation_id)
                    or self._is_recalled(account, conversation_id, message_id, channel_id)):
                with self.store.db:
                    self.state.delete_pending_attachment(channel_id, message_id)
                continue
            known_ids = list(dict.fromkeys(json.loads(downloaded_ids_json)))
            new_ids = []
            transient_error = False
            try:
                batch = await self.fetch_attachments(
                    channel_id, message_id, account=account, quiet_stickers=True,
                    skip_asset_ids=set(known_ids), downloaded_ids=new_ids,
                    raise_list_errors=True, defer_transient=True,
                )
            except (SourceError, AgentError, OSError) as exc:
                transient_error = True
                batch = None
                detail = exc.code if isinstance(exc, SourceError) else (
                    exc.error.code if isinstance(exc, AgentError) else type(exc).__name__)
                log.warning("补扫 QQ 待就绪附件失败（%s/%s）：%s", channel_id, message_id, detail)
            new_parts = [item.content for item in batch.items if item.content is not None] if batch is not None else []
            has_pending = transient_error or (
                batch is not None and any(item.status in ("pending", "storage_error") for item in batch.items)
            )
            merged_ids = list(dict.fromkeys([*known_ids, *new_ids]))
            supplement = None
            if new_parts:
                digest = hashlib.sha256(
                    json.dumps([f"{channel_id}:{message_id}",
                                sorted(part.path for part in new_parts if part.path)]).encode()
                ).hexdigest()
                supplement_key = f"{channel_id}:attachment-update:{digest}"
                supplement = RawEvent(
                    dedup_key=supplement_key,
                    occurred_at=datetime.now(timezone.utc),
                    seen_from=self.channels[channel_id].seen_from,
                    from_self=bool(from_self),
                    place=Place.model_validate_json(place_json),
                    sender=Sender.model_validate_json(sender_json),
                    reply_to=source_id,
                    content=[RawContent(type="text", text="[补收附件]"), *new_parts],
                )
            next_attempt = attempts + 1
            with self.store.db:
                self.store.db.execute("BEGIN IMMEDIATE")
                if supplement is not None and not self.seen(channel_id, supplement.dedup_key):
                    self.store.enqueue(channel_id, supplement)
                    enqueued += 1
                if not has_pending or next_attempt >= len(delays):
                    self.state.delete_pending_attachment(channel_id, message_id)
                else:
                    self.state.update_pending_attachment(
                        channel_id, message_id,
                        downloaded_ids=json.dumps(merged_ids),
                        attempts=next_attempt,
                        next_retry_at=time.time() + delays[next_attempt],
                    )
        return enqueued

    async def refresh_health(self):
        body = await self.source.health()
        self.account_states = body.get("accounts") or {}
        self.online.clear()
        if not self.shared:
            return
        # 只比较共群助手的采集和隧道状态，忽略时间戳等字段。
        snapshot = {}
        for primary in set(self.shared.values()):
            state = self.account_states.get(self.bindings[primary].account) or {}
            snapshot[primary] = (state.get("state"), (state.get("tunnel") or {}).get("state"))

        if snapshot != self._accounts_snapshot or time.monotonic() >= self._accounts_due:
            try:
                items = (await self.source.get("/v1/accounts"))["items"]
                self._accounts = {item["id"]: item for item in items}
                interval = self._accounts_refresh_s
            except (SourceError, KeyError, TypeError) as exc:
                log.warning("QQ 助手连接状态不可用，由大号接管：%s", type(exc).__name__)
                self._accounts = {}
                interval = self._accounts_retry_s
            self._accounts_snapshot = snapshot
            self._accounts_due = time.monotonic() + random.uniform(*interval)

        for primary, (state, tunnel) in snapshot.items():
            account = self.bindings[primary].account
            info = self._accounts.get(account, {})
            if (self.channels[primary].enabled and account not in self.push_errors
                    and state in ("live", "catchup") and tunnel in (None, "disabled", "connected")
                    and info.get("status") == "online" and info.get("collectionState") in ("live", "catchup")):
                self.online.add(primary)
            self.state.update_fallback(primary, primary in self.online)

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
        try:
            if await self.retry_pending_attachments():
                await self.flush(max_batches=page_batches)
        except (sqlite3.Error, OSError) as exc:
            self.last_error = type(exc).__name__
            log.warning("QQ 适配器补扫存储失败，下一轮重试：%s", self.last_error)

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
