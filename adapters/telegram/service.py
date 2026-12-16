"""Durable polling and sending for Telegram channels."""
import asyncio
from contextlib import contextmanager
from datetime import datetime
import hashlib
import logging
from pathlib import Path, PurePosixPath
import time

import httpx

from adapters.kit import EventPusher
from adapters.kit.media import clean_filename, content_type, media_name, media_type, save_media
from hypo_agent.comms import VERBATIM_SEND_PREFIX
from hypo_agent.inbox.media import image_mime
from hypo_agent.outbound.telegram_html import markdown_to_telegram_html_chunks
from hypo_agent.schema import (
    AdapterCapabilities, AdapterSend, AdapterSent, AgentError, Health, OpsEventRequest, OpsEventResponse,
    RawEvent, SendStatus, TelegramNotifyRequest, now,
)
from .agenda.controller import AgendaController
from .agenda.store import AgendaStore
from .agenda.works_client import WorksClient
from .client import TelegramError, _length, media_method, message_chunks
from .config import TopicDirectory, allowed_chat, resolve_destination
from .diagnostics import log_id
from .issues_board import IssuesBoardSync
from .mapping import DEFAULT_MIME, DOWNLOAD_LIMIT, incoming_media, to_raw_event
from .works_undo import handle_works_undo

log = logging.getLogger(__name__)
UNCONFIRMED_SEND = "Telegram 发送结果尚未确认"
EDIT_RETRY_TTL_S = 300
EDIT_PHASES = {"editing": "unknown_edit", "editing_legacy": "unknown_legacy_edit"}
FALLBACK_UNCONFIRMED = "Telegram 新通知的发送结果尚未确认。如需另发，请使用新的发送编号"


class TelegramAdapter:
    def __init__(self, config, channels, store, clients, core_http, core_url, *,
                 agenda_db=None, works_transport=None, works_undo_transport=None, console_token=None):
        self.config, self.store, self.clients = config, store, clients
        self.works_undo_transport = works_undo_transport
        self.works_undo_lock = asyncio.Lock()
        self.channels = {channel.id: channel for channel in channels}
        self.bindings = {binding.channel_id: binding for binding in config.channels}
        self.topics = {key: TopicDirectory.load(binding.topics_file) for key, binding in self.bindings.items()}
        self.pusher = EventPusher(store, core_http, core_url, config.push_batch_size)
        self.files_root = Path(config.core_files_dir).expanduser().resolve() if config.core_files_dir else None
        self.last_ok, self.last_error = {}, {}
        self.bot_identities = {}
        self.poll_locks = {key: asyncio.Lock() for key in self.bindings}
        store.db.executescript("""
            CREATE TABLE IF NOT EXISTS tg_state(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS tg_sends(
                channel_id TEXT NOT NULL, snd_id TEXT NOT NULL, place_id TEXT NOT NULL,
                topic TEXT, state TEXT NOT NULL, channel_message_id TEXT, sent_at TEXT,
                PRIMARY KEY(channel_id, snd_id)
            );
            CREATE INDEX IF NOT EXISTS tg_message_lookup ON tg_sends(channel_id,channel_message_id);
            CREATE TABLE IF NOT EXISTS tg_send_progress(
                channel_id TEXT NOT NULL, snd_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
                next_part INTEGER NOT NULL, PRIMARY KEY(channel_id, snd_id)
            );
            CREATE TABLE IF NOT EXISTS tg_works_undo(
                channel_id TEXT NOT NULL, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                callback_data TEXT NOT NULL, note TEXT NOT NULL,
                PRIMARY KEY(channel_id, chat_id, message_id, callback_data)
            );
        """)
        if not any(col[1] == "kind" for col in store.db.execute("PRAGMA table_info(tg_send_progress)")):
            store.db.execute("ALTER TABLE tg_send_progress ADD COLUMN kind TEXT")
        with self.transaction():
            store.db.execute("UPDATE tg_sends SET state='unknown' WHERE state='sending'")
            for phase, unknown in EDIT_PHASES.items():
                store.db.execute("UPDATE tg_sends SET state=?, sent_at=? WHERE state=?",
                                 (unknown, now().isoformat(), phase))
        self.agendas = {}
        self.agenda_store = None
        self.issues_boards = self._configure_issues_boards()
        self._issues_console_token = console_token
        if self.issues_boards and not console_token:
            raise ValueError("启用 Telegram 问题总表需要 Core 控制台令牌")
        self._configure_agendas(agenda_db, works_transport, console_token)

    def _configure_issues_boards(self):
        boards = {}
        for key, binding in self.bindings.items():
            config = binding.issues_board
            if not (config and config.enabled and self.channels[key].enabled):
                continue
            if self.capabilities(key).read_only:
                raise ValueError("启用 Telegram 问题总表需要可发送渠道")
            topics = self.topics[key]
            if topics.chat_id not in binding.allowed_chat_ids:
                raise ValueError("Telegram 问题总表须使用白名单会话的话题目录")
            try:
                thread_id = topics.resolve(topics.chat_id, config.topic.strip())
            except AgentError:
                raise ValueError("无法解析 Telegram 问题总表话题") from None
            boards[key] = IssuesBoardSync(self.clients[key], self.store, channel_id=key,
                                          chat_id=topics.chat_id, thread_id=thread_id)
        return boards

    def _configure_agendas(self, db_path, transport, console_token):
        enabled = [(key, binding) for key, binding in self.bindings.items()
                   if self.channels[key].enabled and binding.agenda and binding.agenda.enabled]
        if not enabled:
            return
        lock = asyncio.Lock()
        destinations = []
        for key, binding in enabled:
            config, topics = binding.agenda, self.topics[key]
            if self.capabilities(key).read_only or config.owner_user_id is None:
                raise ValueError("启用 Telegram 日程需要可发送渠道和 owner_user_id")
            chat_id = topics.chat_id
            if chat_id is None and len(binding.allowed_chat_ids) == 1:
                chat_id = binding.allowed_chat_ids[0]
            if chat_id not in binding.allowed_chat_ids:
                raise ValueError("Telegram 日程话题须属于白名单会话")
            try:
                thread_id = topics.resolve(chat_id, config.topic.strip())
            except AgentError:
                raise ValueError("无法解析 Telegram 日程话题") from None
            destinations.append((key, config, chat_id, thread_id))
        self.agenda_store = AgendaStore(db_path)
        for key, config, chat_id, thread_id in destinations:
            title = self.topics[key].names().get(thread_id) or "日程与提醒"
            archive = self._archive_sender(config.topic.strip(), title, console_token) if config.core_archive_enabled else None
            self.agendas[key] = AgendaController(
                config, self.clients[key], WorksClient(config.works_url, transport=transport), self.agenda_store, lock,
                channel_id=key, chat_id=chat_id, thread_id=thread_id, archive=archive,
            )

    def _archive_sender(self, topic, title, token):
        if not token:
            log.warning("Telegram 日程归档需要 Core 控制台令牌")

        async def archive(dedup_key, text):
            if not token:
                return False
            request = OpsEventRequest(dedup_key=dedup_key, topic=topic, topic_title=title, text=text,
                                      source="telegram-agenda", source_label="日程与提醒", severity="notice")
            try:
                response = await self.pusher.http.post(self.pusher.core_url + "/v1/console/ops-events",
                    headers={"Authorization": f"Bearer {token}"}, json=request.model_dump(mode="json"),
                    timeout=httpx.Timeout(15.0, connect=3.0))
                response.raise_for_status()
                OpsEventResponse.model_validate(response.json())
            except (httpx.HTTPError, ValueError):
                log.warning("Core 未确认 Telegram 日程归档")
                return False
            return True

        return archive

    async def close_agendas(self):
        await asyncio.gather(*(agenda.works.aclose() for agenda in self.agendas.values()))
        if self.agenda_store is not None:
            self.agenda_store.close()

    @contextmanager
    def transaction(self):
        self.store.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.store.db.execute("ROLLBACK")
            raise
        else:
            self.store.db.execute("COMMIT")

    def capabilities(self, channel_id):
        binding, channel = self.bindings[channel_id], self.channels[channel_id]
        can_send = binding.allow_send and channel.seen_from != "owner"
        return AdapterCapabilities(can_send=can_send, can_send_file=can_send, can_send_voice=can_send,
            # The send plan chunks rendered text and persists progress under snd_id.
            read_only=not can_send, supports_topics=True, reports_members=False)

    def parse_destination(self, binding, place_id, topic):
        return resolve_destination(binding, self.topics[binding.channel_id], place_id, topic)

    def _send_row(self, channel_id, snd_id):
        return self.store.db.execute(
            "SELECT state, channel_message_id FROM tg_sends WHERE channel_id=? AND snd_id=?",
            (channel_id, snd_id)).fetchone()

    async def send_status(self, channel_id, snd_id) -> SendStatus:
        row = self._send_row(channel_id, snd_id)
        if row and row[0] in ("sent", "deleted"):
            return SendStatus(state="sent", channel_message_id=row[1])
        if row and row[0] != "ready":
            log.info("delivery_status snd_id=%s state=%s", log_id(snd_id), row[0])
            raise AgentError("unavailable", UNCONFIRMED_SEND, retryable=True)
        if row and row[1] is not None:
            raise AgentError("duplicate", "Telegram 已发送部分内容，请用原发送编号续发", retryable=True)
        return SendStatus(state="not_seen")

    @staticmethod
    def _edit_pending(delay, message=UNCONFIRMED_SEND):
        error = AgentError("unavailable", message, retryable=True)
        error.error.retry_after_s = delay
        return error

    def _resume_edit(self, key, state, edit_id):
        if edit_id is None:
            raise AgentError("unavailable", UNCONFIRMED_SEND, retryable=False)
        stamp, = self.store.db.execute(
            "SELECT sent_at FROM tg_sends WHERE channel_id=? AND snd_id=?", key).fetchone()
        if state == "unknown":
            if stamp is not None:
                # A new send (including an edit's fallback) may already have delivered.
                raise AgentError("unavailable", FALLBACK_UNCONFIRMED, retryable=False)
            # Older rows did not distinguish an edit from its fallback send. Safely
            # retry the edit after a grace period, with no automatic fallback.
            state = "unknown_legacy_edit"
            stamp = now().isoformat()
            self.store.db.execute("UPDATE tg_sends SET state=?, sent_at=? WHERE channel_id=? AND snd_id=?",
                                  (state, stamp, *key))
        remaining = EDIT_RETRY_TTL_S - (now() - datetime.fromisoformat(stamp)).total_seconds()
        if remaining > 0:
            raise self._edit_pending(remaining)
        return "editing_legacy" if state == "unknown_legacy_edit" else "editing"

    def _mark_unknown(self, key, phase):
        # In an unknown state sent_at records the last attempt, not a send receipt.
        self.store.db.execute("UPDATE tg_sends SET state=?, sent_at=? WHERE channel_id=? AND snd_id=?",
                              (EDIT_PHASES.get(phase, "unknown"), now().isoformat(), *key))
        log.warning("delivery_unknown snd_id=%s phase=%s next_action=query_send_status", log_id(key[1]), phase)

    def _file(self, part):
        relative = PurePosixPath(part.path or "")
        if (not self.files_root or not part.path or relative.is_absolute()
                or ".." in relative.parts or "\\" in part.path):
            raise AgentError("invalid_request", "附件必须位于核心文件目录内")
        try:
            path = (self.files_root / relative).resolve()
            if not path.is_relative_to(self.files_root) or not path.is_file():
                raise ValueError
        except (OSError, RuntimeError, ValueError):
            raise AgentError("invalid_request", "附件必须是核心文件目录内的可读文件") from None
        return path

    def _reply_target(self, channel_id, chat_id, thread_id, reply):
        if not isinstance(reply, str):
            raise AgentError("invalid_request", "Telegram 回复需要原消息编号")
        prefix = f"{channel_id}:{chat_id}:"
        message_id = self._message_id(reply.removeprefix(prefix))
        place = str(chat_id) if thread_id is None else f"{chat_id}:{thread_id}"
        # A numeric ID is scoped to this chat by Telegram. Check locally known topics too.
        incoming = self.store.db.execute(
            "SELECT json_extract(event, '$.place.id') FROM pending WHERE channel=? AND dedup_key=?",
            (channel_id, prefix + str(message_id))).fetchone()
        sent = self.store.db.execute(
            "SELECT place_id,topic FROM tg_sends WHERE channel_id=? AND channel_message_id=? "
            "AND (place_id=? OR place_id LIKE ?)",
            (channel_id, str(message_id), str(chat_id), f"{chat_id}:%")).fetchone()
        if (incoming and incoming[0] != place or sent and self.parse_destination(
                self.bindings[channel_id], *sent) != (chat_id, thread_id)):
            raise AgentError("invalid_request", "Telegram 回复目标不在当前话题")
        return message_id

    async def change_sent(self, channel_id, snd_id, *, text=None):
        if not self.channels[channel_id].enabled or self.capabilities(channel_id).read_only:
            raise AgentError("forbidden", "Telegram 渠道未启用发送")
        row = self.store.db.execute("""
            SELECT s.state,s.place_id,s.channel_message_id,p.next_part,p.kind
            FROM tg_sends s JOIN tg_send_progress p USING(channel_id,snd_id)
            WHERE channel_id=? AND snd_id=?""", (channel_id, snd_id)).fetchone()
        if not row or row[0] not in ("sent", "deleted"):
            raise AgentError("not_found", "没有该发送编号的已送达记录")
        state, place_id, receipt, count, kind = row
        chat_id = allowed_chat(self.bindings[channel_id], place_id)
        if count != 1 or kind not in ("text", "file"):
            raise AgentError("invalid_request", "仅支持更正或撤回由本适配器发送的单条消息")
        message_id = self._message_id(receipt)
        client = self.clients[channel_id]
        try:
            if text is None:
                if state != "deleted":
                    if await client.delete_message(chat_id, message_id) is not True:
                        raise TelegramError("Telegram 未确认撤回", ambiguous=True)
                    # Retain the original receipt so Core cannot resend a withdrawn message.
                    self.store.db.execute("UPDATE tg_sends SET state='deleted' WHERE channel_id=? AND snd_id=?",
                                          (channel_id, snd_id))
            else:
                if state == "deleted":
                    raise AgentError("not_found", "Telegram 消息已撤回")
                if kind != "text" or not text.strip() or _length(text) > 4096:
                    raise AgentError("invalid_request", "只能原地编辑单条非空文本，最长 4096 个 UTF-16 单位")
                edited = await client.edit_message_text(chat_id, message_id, text=text)
                if not isinstance(edited, dict) or edited.get("message_id") != message_id:
                    raise TelegramError("Telegram 未确认编辑", ambiguous=True)
        except TelegramError as exc:
            if text is None or not exc.not_modified:
                raise self._send_error(exc) from None
        return AdapterSent(channel_message_id=receipt)

    @staticmethod
    def _send_error(exc):
        code = {400: "invalid_request", 401: "unauthorized", 403: "forbidden",
                429: "rate_limited"}.get(exc.status, "unavailable")
        error = AgentError(code, str(exc), retryable=not exc.ambiguous and exc.status in (None, 429))
        error.error.retry_after_s = exc.retry_after
        return error

    async def send(self, channel_id, body: AdapterSend) -> AdapterSent:
        return await self._send(channel_id, body, body.place_id, body.disable_notification)

    async def notify(self, channel_id, body: TelegramNotifyRequest) -> AdapterSent:
        binding = self.bindings[channel_id]
        place_id = str(binding.allowed_chat_ids[0]) if body.place_id is None else body.place_id
        return await self._send(channel_id, body, place_id, body.silent)

    async def _send(self, channel_id, body, place_id, silent):
        if not self.channels[channel_id].enabled or self.capabilities(channel_id).read_only:
            raise AgentError("forbidden", "Telegram 渠道未启用发送")
        binding = self.bindings[channel_id]
        allowed_chat(binding, place_id)
        key = (channel_id, body.snd_id)
        row = self._send_row(*key)
        if row and row[0] in ("sent", "deleted"):
            return AdapterSent(channel_message_id=row[1])
        state = row[0] if row else "ready"
        if state in EDIT_PHASES:
            raise self._edit_pending(1)
        if state == "sending" or (state != "ready" and not getattr(body, "edit_message_id", None)):
            raise AgentError("unavailable", UNCONFIRMED_SEND, retryable=False)
        chat_id, thread_id = self.parse_destination(binding, place_id, body.topic)
        if silent is None:
            aliases = self.topics[channel_id].aliases(chat_id, thread_id)
            silent = bool(aliases.intersection(binding.silent_topics))

        client = self.clients[channel_id]
        parts = []
        edit_id = replace_id = None
        if isinstance(body, TelegramNotifyRequest):
            edit_id = self._message_id(body.edit_message_id)
            replace_id = self._message_id(body.replace_message_id)
            parts.extend((client.send_message, text, {"parse_mode": mode})
                         for text, mode in message_chunks(body.text, body.parse_mode))
            if parts and body.reply_markup is not None:
                parts[0][2]["reply_markup"] = body.reply_markup
        else:
            verbatim = body.snd_id.startswith(VERBATIM_SEND_PREFIX)
            contents = body.content
            # Core expands a file and its accompanying text as separate parts.
            # Preserve the original part numbering when resuming pre-caption sends.
            legacy_parts = row and row[1] is not None and self.store.db.execute(
                "SELECT 1 FROM tg_send_progress WHERE channel_id=? AND snd_id=? AND kind IS NULL", key).fetchone()
            if not legacy_parts and len(contents) == 2 and {part.type for part in contents} == {"text", "file"}:
                media, description = contents if contents[0].type == "file" else reversed(contents)
                if not media.text and media_method(media.mime or "") in ("send_voice", "send_video"):
                    contents = [media.model_copy(update={"text": description.text})]
            for content in contents:
                if content.type == "text":
                    raw_text = content.text or ""
                    chunks = (message_chunks(raw_text) if verbatim
                              else markdown_to_telegram_html_chunks(raw_text))
                    parts.extend((client.send_message, text, {"parse_mode": mode} if mode else {})
                                 for text, mode in chunks)
                else:
                    mime = content.mime or "application/octet-stream"
                    method = getattr(client, media_method(mime))
                    extra = {"name": content.name, "mime": mime}
                    parts.append((method, self._file(content), extra))
                    if not legacy_parts and content.text and content.text.strip():
                        caption = content.text.encode("utf-16-le")[:2048].decode("utf-16-le", errors="ignore")
                        extra["caption"] = caption
                        parts.extend((client.send_message, part, {})
                                     for part, _ in message_chunks(content.text[len(caption):]))
            if parts and body.reply_to is not None:
                parts[0][2]["reply_to_message_id"] = self._reply_target(channel_id, chat_id, thread_id, body.reply_to)
        if not parts:
            raise AgentError("invalid_request", "没有可发送的 Telegram 消息内容")
        if edit_id is not None and len(parts) != 1:
            raise AgentError("invalid_request", "Telegram 多段文本无法原地编辑，请缩短后重试")

        fingerprint = hashlib.sha256(
            f"{chat_id}:{thread_id}:{silent}:{body.model_dump_json()}".encode()).hexdigest()
        with self.transaction():
            if state == "ready":
                self.store.db.execute("INSERT OR IGNORE INTO tg_sends VALUES (?,?,?,?,'ready',NULL,NULL)",
                                      (*key, str(chat_id) if thread_id is None else f"{chat_id}:{thread_id}", body.topic))
                self.store.db.execute(
                    "INSERT OR IGNORE INTO tg_send_progress(channel_id,snd_id,fingerprint,next_part) VALUES (?,?,?,0)",
                    (*key, fingerprint))
            progress = self.store.db.execute(
                "SELECT fingerprint, next_part FROM tg_send_progress WHERE channel_id=? AND snd_id=?", key).fetchone()
            if not progress:
                raise AgentError("unavailable", UNCONFIRMED_SEND, retryable=False)
            if progress[0] != fingerprint:
                raise AgentError("duplicate", "同一发送编号的内容不一致")

        phase = "editing" if edit_id is not None else "sending"
        if state != "ready":
            phase = self._resume_edit(key, state, edit_id)
        index = progress[1]
        sent_new = edit_id is None
        for pos in range(index, len(parts)):
            method, value, extra = parts[pos]
            claimed = self.store.db.execute(
                """UPDATE tg_sends SET state=?, sent_at=? WHERE channel_id=? AND snd_id=? AND state=?
                   AND EXISTS (SELECT 1 FROM tg_send_progress p
                       WHERE p.channel_id=tg_sends.channel_id AND p.snd_id=tg_sends.snd_id AND p.next_part=?)""",
                (phase, now().isoformat(), *key, state, pos))
            if not claimed.rowcount:
                row = self._send_row(*key)
                if row[0] == "sent":
                    return AdapterSent(channel_message_id=row[1])
                raise AgentError("unavailable", UNCONFIRMED_SEND, retryable=False)
            try:
                options = dict(extra, message_thread_id=thread_id, disable_notification=silent)
                unchanged = False
                try:
                    if edit_id is None:
                        receipt = await method(chat_id, value, **options)
                    else:
                        try:
                            receipt = await client.edit_message_text(chat_id, edit_id, text=value, **extra)
                        except TelegramError as exc:
                            if exc.not_modified:
                                receipt = {"message_id": edit_id}
                                unchanged = True
                            elif exc.not_found:
                                if phase == "editing_legacy":
                                    raise
                                # Persist the new-send phase before issuing the
                                # non-idempotent fallback, including for restarts.
                                phase = "sending"
                                self.store.db.execute(
                                    "UPDATE tg_sends SET state=?, sent_at=? WHERE channel_id=? AND snd_id=?",
                                    (phase, now().isoformat(), *key))
                                receipt = await method(chat_id, value, **options)
                                sent_new = True
                            else:
                                raise
                except TelegramError as exc:
                    if (method not in (client.send_photo, client.send_video, client.send_voice)
                            or exc.status != 400 or exc.ambiguous or exc.category == "InvalidTopic"):
                        raise
                    receipt = await client.send_document(chat_id, value, **options)
                if (not isinstance(receipt, dict) or type(receipt.get("message_id")) is not int
                        or (not sent_new and receipt["message_id"] != edit_id)):
                    raise TelegramError("Telegram 未返回有效的消息编号", ambiguous=True)

                last = pos + 1 == len(parts)
                received_id = body.edit_message_id if unchanged else str(receipt["message_id"])
                with self.transaction():
                    kind = ("text" if method == client.send_message else "file") if sent_new else "edit"
                    self.store.db.execute(
                        """UPDATE tg_send_progress SET next_part=?,kind=CASE WHEN next_part=0 THEN ? ELSE kind END
                           WHERE channel_id=? AND snd_id=?""", (pos + 1, kind, *key))
                    self.store.db.execute(
                        """UPDATE tg_sends SET state=?, channel_message_id=COALESCE(channel_message_id,?), sent_at=?
                           WHERE channel_id=? AND snd_id=?""",
                        ("sent" if last else "ready", received_id,
                         now().isoformat() if last else None, *key))
            except TelegramError as exc:
                if exc.ambiguous or phase == "editing_legacy":
                    self._mark_unknown(key, phase)
                else:
                    self.store.db.execute(
                        "UPDATE tg_sends SET state='ready', sent_at=NULL WHERE channel_id=? AND snd_id=?", key)
                if phase == "editing_legacy" and exc.not_found:
                    raise self._edit_pending(EDIT_RETRY_TTL_S,
                        "Telegram 原消息无法编辑。如需另发，请使用新的发送编号") from None
                if exc.ambiguous and phase in EDIT_PHASES:
                    raise self._edit_pending(EDIT_RETRY_TTL_S) from None
                if exc.ambiguous and edit_id is not None:
                    raise AgentError("unavailable", FALLBACK_UNCONFIRMED, retryable=False) from None
                error = self._send_error(exc)
                if pos and not exc.ambiguous:
                    error = AgentError("duplicate", f"Telegram 已发送部分内容，{exc}。请用原发送编号续发",
                                       retryable=error.error.retryable)
                    error.error.retry_after_s = exc.retry_after
                raise error from None
            except BaseException:
                self._mark_unknown(key, phase)
                raise
        result = AdapterSent(channel_message_id=self._send_row(*key)[1])
        if replace_id is not None and sent_new and str(replace_id) != result.channel_message_id:
            try:
                await client.delete_message(chat_id, replace_id)
            except TelegramError:
                log.warning("Telegram 未确认删除旧通知")
        return result

    @staticmethod
    def _message_id(value):
        if value is None:
            return None
        if not value.isascii() or not value.isdecimal() or len(value) > 19 or int(value) <= 0:
            raise AgentError("invalid_request", "Telegram 消息编号格式不正确")
        return int(value)

    def offset(self, channel_id):
        row = self.store.db.execute("SELECT value FROM tg_state WHERE key=?", (f"update_offset:{channel_id}",)).fetchone()
        return int(row[0]) if row else 0

    async def _unavailable_callback(self, channel_id, query):
        if isinstance(query_id := query.get("id"), str) and query_id:
            try:
                await self.clients[channel_id].answer_callback_query(query_id, "日程卡片暂不可用")
            except TelegramError:
                log.warning("Telegram 未确认日程按钮应答")

    async def receive_media(self, channel_id, msg, event, *, retry=False):
        client = self.clients[channel_id]
        for kind, media in incoming_media(msg):
            try:
                info = await client.get_file(media["file_id"])
                if not isinstance(info, dict) or not isinstance(file_path := info.get("file_path"), str):
                    raise TelegramError("Telegram 未返回附件路径", status=404)
                if type(size := info.get("file_size")) is int and size > DOWNLOAD_LIMIT:
                    raise TelegramError("Telegram 附件超过下载大小上限", status=413)
                data, received_mime = await client.download_file(file_path, DOWNLOAD_LIMIT)
                mime = image_mime(data[:16]) or media_type(media.get("mime_type"), received_mime, DEFAULT_MIME.get(kind))
                supplied_name = clean_filename(media.get("file_name"))
                name = supplied_name or clean_filename(file_path) or kind
                if kind == "thumbnail":
                    name = "视频封面_" + name
                variant = "thumbnail" if kind == "thumbnail" else None
                if not (kind == "document" and supplied_name and Path(supplied_name).suffix):
                    name = media_name(name, mime)
                part = await asyncio.to_thread(save_media, self.files_root, channel_id, name, mime, data,
                                               kind=content_type(kind, mime, variant))
                event.content.append(part)
            except (TelegramError, OSError, ValueError, RuntimeError) as exc:
                status = getattr(exc, "status", None)
                reason = f"HTTP {status}" if status else getattr(exc, "category", type(exc).__name__)
                if kind == "thumbnail":
                    log.warning("Telegram 视频封面不可获取（%s）", reason)
                    continue
                temporary = isinstance(exc, OSError) or (
                    isinstance(exc, TelegramError) and (status is None or status == 429 or status >= 500))
                if temporary and not retry:
                    if isinstance(exc, TelegramError):
                        raise
                    raise TelegramError("Telegram 附件暂时无法保存", category=reason) from None
                log.warning("Telegram 附件不可获取（%s）", reason)
                event.content[0].text += f"\n[附件未保存：{reason}，可补取 file_id={media['file_id']}]"

    async def _incoming(self, channel_id, update, retry):
        agenda = self.agendas.get(channel_id)
        query = update.get("callback_query")
        try:
            if isinstance(query, dict):
                data = query.get("data")
                if isinstance(data, str) and data.startswith("ag:"):
                    if agenda:
                        await agenda.handle_callback(query)
                    else:
                        await self._unavailable_callback(channel_id, query)
                elif isinstance(data, str) and data.startswith("works_undo:"):
                    await handle_works_undo(self, channel_id, query)
                return None
            if agenda and (action := agenda.message_action(update.get("message"))) is not None:
                await agenda.handle_message(action, update["update_id"])
                return None
        except Exception as exc:
            log.warning("Telegram 卡片处理失败（%s）", type(exc).__name__)
            return None
        channel, binding = self.channels[channel_id], self.bindings[channel_id]
        topics = self.topics[channel_id]
        msg = update.get("message")
        chat = (msg.get("chat") or {}) if isinstance(msg, dict) else {}
        chat_id = chat.get("id") if isinstance(chat, dict) else None
        if type(chat_id) is not int or chat_id not in binding.allowed_chat_ids:
            return None
        text = msg.get("text") or msg.get("caption")
        reply = msg.get("reply_to_message")
        sender = reply.get("from") if isinstance(reply, dict) else None
        bot_reply = isinstance(sender, dict) and sender.get("is_bot") is True
        if (chat.get("type") != "private" and channel_id not in self.bot_identities
                and (bot_reply or (isinstance(text, str) and "@" in text))):
            # The Core account label need not be the Bot API username.
            bot = await self.clients[channel_id].get_me()
            username = bot.get("username") if isinstance(bot, dict) else None
            bot_id = bot.get("id") if isinstance(bot, dict) else None
            bot_id = bot_id if type(bot_id) is int else None
            username = username if isinstance(username, str) else ""
            if not username and bot_id is None:
                raise TelegramError("Telegram 未返回 Bot 身份")
            self.bot_identities[channel_id] = (username, bot_id)
        username, bot_id = self.bot_identities.get(channel_id, ("", None))
        try:
            event = to_raw_event(binding, channel, update,
                topic_names=topics.names() if chat_id == topics.chat_id else {},
                bot_username=username, bot_id=bot_id)
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError, OSError):
            log.warning("跳过格式无效的 Telegram 更新")
            return None
        if event is not None and self.files_root is not None:
            await self.receive_media(channel_id, msg, event, retry=retry)
        return event

    async def poll_once(self, channel_id=None, *, timeout=None):
        if channel_id is None:
            await asyncio.gather(*(self.poll_once(key, timeout=timeout)
                                   for key, channel in self.channels.items() if channel.enabled))
            return
        channel = self.channels[channel_id]
        if not channel.enabled:
            return
        async with self.poll_locks[channel_id]:
            try:
                offset = self.offset(channel_id)
                try:
                    updates = await self.clients[channel_id].get_updates(
                        offset, self.config.poll_timeout_s if timeout is None else timeout)
                    retry_key = f"media_retry:{channel_id}"
                    retry = self.store.db.execute("SELECT value FROM tg_state WHERE key=?", (retry_key,)).fetchone()
                    events, failure = [], None
                    next_offset = offset
                    valid = (u for u in updates if isinstance(u, dict) and type(u.get("update_id")) is int
                             and u["update_id"] >= offset)
                    for update in sorted(valid, key=lambda u: u["update_id"]):
                        update_id = update["update_id"]
                        try:
                            event = await self._incoming(channel_id, update, retry == (str(update_id),))
                        except TelegramError as exc:
                            failure = exc
                            break
                        if event is not None:
                            events.append(event)
                        next_offset = update_id + 1
                    # Persist only the completed prefix, including its pending Core events.
                    with self.transaction():
                        if failure is not None:
                            self.store.db.execute("INSERT OR REPLACE INTO tg_state VALUES (?,?)",
                                                  (retry_key, str(update_id)))
                        elif retry and next_offset > int(retry[0]):
                            self.store.db.execute("DELETE FROM tg_state WHERE key=?", (retry_key,))
                        self.store.db.executemany(
                            "INSERT OR IGNORE INTO pending(channel,dedup_key,event) VALUES (?,?,?)",
                            ((channel_id, event.dedup_key, event.model_dump_json()) for event in events))
                        if next_offset != offset:
                            self.store.db.execute("INSERT OR REPLACE INTO tg_state VALUES (?,?)",
                                                  (f"update_offset:{channel_id}", str(next_offset)))
                    if failure is not None:
                        raise failure
                except TelegramError:
                    await self.pusher.flush(channel_id, channel.token)
                    raise
                await self.pusher.flush(channel_id, channel.token)
            except Exception as exc:
                self.last_error[channel_id] = type(exc).__name__
                raise
            if channel_id in self.pusher.consecutive_failures:
                return
            self.last_ok[channel_id] = time.monotonic()
            self.last_error.pop(channel_id, None)

    async def _poll_channel(self, channel_id):
        backoff = 0
        while True:
            pause = self.config.poll_interval_s
            try:
                await self.poll_once(channel_id, timeout=None if channel_id in self.last_ok else 0)
            except TelegramError as exc:
                offline = exc.status is None or exc.status >= 500
                backoff = min(30, backoff * 2 or 1) if offline else 0
                pause = max(pause, exc.retry_after or 0, backoff)
                log.warning("poll_cycle channel=%s error=%s status=%s retry_in_s=%s", channel_id, exc.category, exc.status, pause)
            except Exception as exc:
                log.warning("poll_cycle channel=%s error=%s retry_in_s=%s", channel_id, type(exc).__name__, pause)
            else:
                backoff = 0
            await asyncio.sleep(pause)

    async def run_forever(self):
        async with asyncio.TaskGroup() as group:
            for key, channel in self.channels.items():
                if channel.enabled:
                    group.create_task(self._poll_channel(key))
            for agenda in self.agendas.values():
                group.create_task(agenda.run_loop())
            for key, board in self.issues_boards.items():
                group.create_task(board.run_loop(self.pusher.http, self.pusher.core_url, self._issues_console_token,
                                                 self.bindings[key].issues_board.sync_interval_s))

    def health(self, channel_id):
        last_ok = self.last_ok.get(channel_id)
        received = self.store.db.execute(
            "SELECT event FROM pending WHERE channel=? ORDER BY rowid DESC LIMIT 1", (channel_id,)).fetchone()
        sent = self.store.db.execute(
            "SELECT MAX(sent_at) FROM tg_sends WHERE channel_id=? AND state='sent'", (channel_id,)).fetchone()
        return Health(
            ok=last_ok is not None and channel_id not in self.last_error
                and time.monotonic() - last_ok <= self.config.health_stale_s,
            last_received_at=RawEvent.model_validate_json(received[0]).occurred_at if received else None,
            last_sent_at=sent[0],
        )
