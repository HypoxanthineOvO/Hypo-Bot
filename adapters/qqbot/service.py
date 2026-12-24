"""Receive QQ events and deliver idempotent, ordered message batches."""
import asyncio
import hashlib
from ipaddress import ip_address
import logging
import mimetypes
import re
import sqlite3
import socket
import time
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

import httpx

from adapters.kit import EventPusher
from adapters.kit.media import DownloadTooLarge, MediaStorageError, clean_filename, save_response_media
from hypo_agent.outbound.markdown_plain import render_markdown_plain
from hypo_agent.schema import AdapterCapabilities, AdapterSend, AdapterSent, AgentError, Health, RawEvent, SendStatus

from .client import FAILURES, QQBotError
from .config import OPENID
from .ledger import QQBotLedger
from .mapping import LIFECYCLE_EVENTS, _message_ids, _string, identify_media, to_raw_event

log = logging.getLogger(__name__)
TEXT_LIMIT = 2000
INBOUND_MEDIA_BYTES = 20 * 1024 * 1024
QQ_ATTACHMENT_HOSTS = ("qpic.cn", "multimedia.nt.qq.com.cn", "qqbot.ugcimg.cn",
                       "ftn.qq.com", "myqcloud.com", "gtimg.cn", "c2c.qq.com", "multimedia.nt.qq.com")
MAX_ATTACHMENT_REDIRECTS = 3
ATTACHMENT_HTTP_TIMEOUT = httpx.Timeout(15, connect=5, pool=5)
# Dispatch is ordered. Keep a shared wall-clock budget instead of waiting per file.
ATTACHMENT_MESSAGE_TIMEOUT = 25
UNCONFIRMED = "QQ 发送结果尚未确认"
PARTIAL_FAILURE = "QQ 已发送部分内容，其余内容发送失败"
MARKDOWN = re.compile(r"(?m)^\s*(?:#{1,6}\s+|>\s+|[-*]\s+|\d+\.\s+)|\*\*\S.*?\*\*|__\S.*?__|~~\S.*?~~|(?<!\w)([*_])\S.*?\1|`[^`]+`|```|\[[^\]]+\]\([^)]+\)|\|[^\n|]+\|", re.S)


class ConfirmedOutcome(AgentError):
    """The attempted message had a definite outcome, so Core can use retryable."""


async def _attachment_addresses(host):
    addresses = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return [ip_address(entry[4][0]) for entry in addresses]


@dataclass(frozen=True)
class Media:
    source: Path | str
    name: str
    file_type: int


@dataclass(frozen=True)
class Text:
    plain: str
    markdown: str | None = None
    mentions: bool = False


def _text_chunks(text, limit=TEXT_LIMIT):
    while len(text) > limit:
        end = max(text.rfind("\n", 0, limit + 1), text.rfind(" ", 0, limit + 1))
        end = end + 1 if limit // 2 <= end < limit else limit
        for link in re.finditer(r"https?://[^\s）]+", text):
            if 0 < link.start() < end < link.end():
                end = link.start()
                break
        yield text[:end]
        text = text[end:]
        limit = TEXT_LIMIT
    if text:
        yield text


class QQBotService:
    def __init__(self, config, channel, store, client, core_http, core_url, *, clock=time.time):
        self.config, self.channel, self.store, self.client = config, channel, store, client
        self.binding = config.channels[0]
        self.ledger = QQBotLedger(store, channel.id)
        self.pusher = EventPusher(store, core_http, core_url, config.push_batch_size)
        self.root = config.core_files_dir.expanduser().resolve()
        self.clock = clock
        self.gateway = None
        self.push_error = None
        self._destination_locks = [asyncio.Lock() for _ in range(64)]

    def capabilities(self) -> AdapterCapabilities:
        can_send = self.channel.enabled and self.binding.allow_send and self.client is not None
        return AdapterCapabilities(
            can_send=can_send, can_send_file=can_send, can_send_voice=can_send,
            read_only=False, max_text_len=10000, supports_topics=False,
            reports_members=False, render_markdown_plain=not self.binding.markdown_support,
            adapter_kind="qqbot", supports_refetch=False,
        )

    def health(self) -> Health:
        row = self.store.db.execute(
            "SELECT event FROM pending WHERE channel=? ORDER BY rowid DESC LIMIT 1", (self.channel.id,),
        ).fetchone()
        sent_at = self.ledger.last_sent()
        return Health(
            ok=bool(self.channel.enabled and self.gateway and self.gateway.ready and not self.push_error),
            last_received_at=RawEvent.model_validate_json(row[0]).occurred_at if row else None,
            last_sent_at=sent_at,
        )

    def health_detail(self) -> dict:
        health = self.health()
        (pending,) = self.store.db.execute(
            "SELECT COUNT(*) FROM pending WHERE channel=? AND accepted=0", (self.channel.id,),
        ).fetchone()
        return {**health.model_dump(mode="json"), "gateway_ready": bool(self.gateway and self.gateway.ready),
                "gateway_error": self.gateway.last_error if self.gateway else None,
                "pending_events": pending, "push_error": self.push_error}

    def _require_client(self):
        if self.client is None or not self.channel.enabled:
            raise AgentError("forbidden", "QQ Bot 渠道未启用")

    async def account_status(self):
        self._require_client()
        me = await self.client.get_me()
        return {**self.health_detail(), "account": {key: me[key] for key in ("id", "username", "bot") if key in me}}

    async def group_status(self, group):
        self._require_client()
        if not OPENID.fullmatch(group) or not self.binding.allows("group", group):
            raise AgentError("forbidden", "QQ 群不在白名单")
        joined = self.ledger.joined(group)
        result = {"gateway_ready": bool(self.gateway and self.gateway.ready), "joined": joined,
                  "group_openid": group, "group_name": self.ledger.group_name(group)}
        if joined is False:
            return result
        state = await self.client.get_group_bot_state(group)
        result["group_name"] = await self._resolve_group_name(group, {}, self.clock())
        result["receive_mode"] = state.get("receive_mode", state.get("msg_receive_mode"))
        result["allow_push"] = next((state[key] for key in (
            "allow_push", "allow_proactive_message", "allow_msg_push", "push_permission"
        ) if key in state), None)
        return result

    async def user_info(self, user):
        self._require_client()
        if not OPENID.fullmatch(user) or not self.binding.allows("direct", user):
            raise AgentError("forbidden", "QQ 用户不在白名单")
        info = await self.client.get_user_info(user)
        return {key: info[key] for key in ("user_openid", "openid", "nickname", "username", "allow_push")
                if key in info}

    def send_detail(self, snd_id):
        record = self.ledger.send_record(snd_id)
        if not record:
            raise AgentError("not_found", "找不到 QQ 发送记录")
        return {"snd_id": snd_id, "state": record.state, "place_id": record.place_id,
                "confirmed_parts": record.next_part, "total_parts": record.total_parts,
                "parts": self.ledger.parts(snd_id)}

    async def recall(self, snd_id):
        if not self.capabilities().can_send:
            raise AgentError("forbidden", "QQ Bot 渠道未启用发送")
        place = self.send_detail(snd_id)["place_id"]
        async with self._destination_locks[hash(place) % len(self._destination_locks)]:
            kind = self._destination(place)
            detail = self.send_detail(snd_id)
            if detail["state"] == "ready" and detail["confirmed_parts"]:
                # Don't send the remainder after the caller withdrew a partial batch.
                self.ledger.set_state(snd_id, "failed")
            for part in detail["parts"]:
                if part["recalled_at"]:
                    part["result"] = "recalled"
                    continue
                age = self.clock() - datetime.fromisoformat(part["sent_at"]).timestamp()
                if not 0 <= age < 120:
                    part["result"] = "expired"
                    continue
                try:
                    await self.client.recall_message(kind, place, part["message_id"])
                except QQBotError as exc:
                    part["result"] = exc.key
                    continue
                part["result"] = "recalled"
                part["recalled_at"] = datetime.fromtimestamp(self.clock(), timezone.utc).isoformat()
                self.ledger.mark_recalled(snd_id, part["part"], part["recalled_at"])
            return {"snd_id": snd_id, "parts": detail["parts"]}

    async def push_pending(self):
        return await self.pusher.flush(self.channel.id, self.channel.token)

    async def run_pusher(self):
        while True:
            try:
                await self.push_pending()
                self.push_error = None
            except (AgentError, sqlite3.Error):
                if not self.push_error:
                    log.warning("QQ Bot 入站事件暂未获得核心确认")
                self.push_error = "push_pending"
            await asyncio.sleep(self.config.push_interval_s)

    async def _resolve_group_name(self, group_openid: str, payload: dict, received_at: float) -> str:
        name = _string(payload.get("group_name")).strip()
        if not name:
            cached = self.ledger.group_name(group_openid)
            if self.client is None or not self.ledger.group_refresh_due(
                    group_openid, received_at, self.config.group_name_ttl_s):
                return cached
            self.ledger.group_backoff(group_openid, received_at + 60)
            try:
                info = await self.client.get_group_info(group_openid)
            except QQBotError:
                return cached
            name = _string(info.get("group_name")).strip()
            if not name:
                return cached
        with self.ledger.transaction():
            self.ledger.set_group_name(group_openid, name, received_at)
            self.ledger.group_backoff(group_openid, 0)
        return name

    async def dispatch(self, event_type, payload, bot_id=""):
        received_at = self.clock()
        if event_type in LIFECYCLE_EVENTS:
            group_openid = _string(payload.get("group_openid"))
            if OPENID.fullmatch(group_openid):
                if event_type == "GROUP_ADD_ROBOT":
                    op_member_openid = _string(payload.get("op_member_openid"))
                    if self.binding.allows("group", group_openid):
                        await self._resolve_group_name(group_openid, payload, received_at)
                    with self.ledger.transaction():
                        self.ledger.observe_place(group_openid, "group")
                        self.ledger.membership(group_openid, True)
                    log.info("QQ Bot 已加入群聊（group_openid=%s, op_member_openid=%s）",
                             group_openid, op_member_openid or "unknown")
                else:
                    with self.ledger.transaction():
                        self.ledger.membership(group_openid, False)
                    log.info("QQ Bot 已移出群聊（group_openid=%s）", group_openid)
            return
        message = to_raw_event(event_type, payload, self.channel, self.binding,
                               received_at=received_at, bot_id=bot_id)
        if message is None:
            if ids := _message_ids(event_type, payload):
                kind, _, place_id, _ = ids
                if not self.binding.allows(kind, place_id):
                    log.info("忽略未放行的 QQ %s会话消息（place_id=%s）",
                             "群聊" if kind == "group" else "私聊", place_id)
            return
        event, msg_id = message.event, message.message_id
        key, place = event.dedup_key, event.place
        group = place.kind == "group"
        if message.reply_idx:
            event.reply_to = self.ledger.message_for_index(place.id, message.reply_idx) or message.reply_idx
        if group and not self.ledger.existing_event(key):
            place.title = await self._resolve_group_name(place.id, payload, received_at) or place.id
        saved = self.ledger.saved_media(key)
        media = await self._inbound_media(message, saved)
        # Only an update can race an acknowledgement for this key.
        updating = self.ledger.existing_event(key)
        lock = self.pusher.locks.setdefault(self.channel.id, asyncio.Lock()) if updating else nullcontext()
        async with lock:
            with self.ledger.transaction():
                previous = self.ledger.existing_event(key)
                if not previous:
                    event.content.extend(part for _, part in media)
                    if not event.content:
                        return
                    self.store.enqueue(self.channel.id, event)
                    self.ledger.observe_place(place.id, place.kind)
                    if group:
                        self.ledger.membership(place.id, True)
                else:
                    original = RawEvent.model_validate_json(previous[0])
                    if original.place.id != place.id or original.sender.account != event.sender.account:
                        return
                    self._supplement(original, message, media)
                self.ledger.save_media(key, media)
                self.ledger.observe_message(
                    place.id, msg_id, message.refidx, min(received_at, event.occurred_at.timestamp()),
                    passive=not event.from_self, reply=message.reply_idx,
                    member=message.member_openid if not event.from_self else None,
                )

    def _supplement(self, original, message, media):
        # Core fingerprints the original body, even if its acknowledgement was lost.
        key = original.dedup_key
        saved = self.ledger.saved_media(key)
        mentioned = message.event.mentions_assistant

        def supplement_key(identity):
            return f"{key}:attachment:{hashlib.sha256(identity.encode()).hexdigest()}"

        added = False
        for identity, part in media:
            if part.path and identity not in saved:
                extra = original.model_copy(update={
                    "dedup_key": supplement_key(identity), "content": [part],
                    "reply_to": message.message_id, "mentions_assistant": mentioned,
                })
                self.store.enqueue(self.channel.id, extra)
                added = True
        if mentioned and not added and not original.mentions_assistant:
            # Upgrade a supplement when possible so a late @ does not resend the body.
            for identity in saved:
                if self.ledger.existing_event(supplement_key(identity)):
                    self.ledger.upgrade_mention(supplement_key(identity))
                    return
            self.ledger.upgrade_mention(key)

    async def _inbound_media(self, message, saved):
        results = []
        remaining = INBOUND_MEDIA_BYTES - sum(saved.values())
        deadline = asyncio.get_running_loop().time() + ATTACHMENT_MESSAGE_TIMEOUT
        for attachment in message.attachments:
            if attachment.identity in saved:
                continue
            part = await self._download_attachment(attachment, remaining, deadline)
            if part.path:
                remaining -= part.size
            results.append((attachment.identity, part))
        return results

    async def _download_attachment(self, attachment, remaining, deadline):
        host = "-"
        status = None

        def fallback(reason):
            # Never log the URL (including its signed query), exception text or filename.
            log.warning("qq_attachment_download_failed reason=%s host=%s status=%s",
                        reason, host, status if status is not None else "-")
            return attachment.placeholder()

        raw_url = attachment.url.strip()
        if not raw_url:
            return fallback("missing_url")
        if raw_url.startswith("//"):
            raw_url = "https:" + raw_url
        elif not re.match(r"^[a-z][a-z0-9+.-]*://", raw_url, re.I):
            raw_url = "https://" + raw_url
        url = None
        try:
            async with asyncio.timeout_at(deadline):
                for hop in range(MAX_ATTACHMENT_REDIRECTS + 1):
                    host = "-"
                    try:
                        url = httpx.URL(raw_url) if url is None else url.join(raw_url)
                        candidate = url.raw_host.decode("ascii")
                        if re.fullmatch(r"[a-z0-9.-]{1,253}", candidate):
                            host = candidate
                        has_userinfo = "@" in urlsplit(raw_url).netloc
                    except (httpx.InvalidURL, ValueError):
                        return fallback("invalid_url")
                    if url.scheme != "https":
                        return fallback("unsupported_scheme")
                    if has_userinfo or url.userinfo or url.port not in {None, 443}:
                        return fallback("invalid_authority")
                    if not any(host == cdn or host.endswith("." + cdn) for cdn in QQ_ATTACHMENT_HOSTS):
                        return fallback("host_not_allowed")
                    if remaining <= 0 or (attachment.size is not None and attachment.size > remaining):
                        return fallback("too_large")
                    if self.client is None:
                        return fallback("client_unavailable")
                    if asyncio.get_running_loop().time() >= deadline:
                        return fallback("message_timeout")
                    addresses = await _attachment_addresses(host)
                    if not addresses or any(not addr.is_global or addr.is_multicast or addr.is_reserved
                                            for addr in addresses):
                        return fallback("address_not_public")
                    address = min(addresses, key=lambda addr: addr.version)
                    async with self.client.attachment_http.stream(
                        "GET", url.copy_with(host=str(address)), timeout=ATTACHMENT_HTTP_TIMEOUT,
                        follow_redirects=False, extensions={"sni_hostname": host},
                        headers={"Host": host, "Accept": "*/*", "Accept-Encoding": "identity", "Cookie": ""},
                    ) as response:
                        status = response.status_code
                        if status in (301, 302, 303, 307, 308) and (location := response.headers.get("Location")):
                            if hop == MAX_ATTACHMENT_REDIRECTS:
                                return fallback("redirect_limit")
                            raw_url = location
                            continue
                        response.raise_for_status()
                        return await save_response_media(
                            response, remaining, self.root, self.channel.id,
                            lambda _head, _mime: (attachment.name, attachment.mime, attachment.kind),
                        )
        except TimeoutError:
            return fallback("message_timeout")
        except httpx.TimeoutException:
            return fallback("http_timeout")
        except httpx.HTTPStatusError:
            return fallback("http_status")
        except MediaStorageError:
            return fallback("storage_error")
        except (httpx.HTTPError, OSError):
            return fallback("http_error")
        except DownloadTooLarge:
            return fallback("too_large")
        except ValueError:
            return fallback("invalid_response")

    def _destination(self, place_id):
        if not OPENID.fullmatch(place_id):
            raise AgentError("invalid_request", "QQ 目标 OpenID 格式不正确")
        if self.ledger.joined(place_id) is False:
            raise AgentError("forbidden", "QQ Bot 已退出该群")
        if place_id in self.binding.allowed_groups:
            return "group"
        if place_id in self.binding.allowed_users:
            return "direct"
        known = self.ledger.place_kind(place_id)
        if known:
            if self.binding.allows(known, place_id):
                return known
        else:
            for kind, allowed, other in (
                ("group", self.binding.allow_all_groups, self.binding.allow_all_users),
                ("direct", self.binding.allow_all_users, self.binding.allow_all_groups),
            ):
                if allowed and not other:
                    return kind
            if self.binding.allow_all_groups and self.binding.allow_all_users:
                raise AgentError("invalid_request", "QQ 目标会话类型未知，请先接收消息或配置白名单")
        raise AgentError("forbidden", "QQ 目标不在发送白名单")

    def _media(self, part) -> Media:
        raw_path = part.path or ""
        if raw_path.lower().startswith(("http://", "https://")):
            try:
                url = httpx.URL(raw_path)
                if not url.host or url.userinfo or url.fragment:
                    raise ValueError
            except (httpx.InvalidURL, ValueError):
                raise AgentError("invalid_request", "QQ 富媒体 URL 格式不正确") from None
            source = str(url)
            filename = clean_filename(part.name, url.path)
            suffix_name = url.path
        else:
            relative = PurePosixPath(raw_path)
            try:
                if not raw_path or ".." in relative.parts or "\\" in raw_path:
                    raise ValueError
                source = (self.root / Path(raw_path)).resolve(strict=True)
                if not source.is_relative_to(self.root) or not source.is_file():
                    raise ValueError
                if source.stat().st_size > self.config.max_upload_bytes:
                    raise QQBotError("file_too_large")
            except (OSError, RuntimeError, ValueError):
                raise AgentError("invalid_request", "QQ 附件必须是核心文件目录内的可读文件") from None
            filename = clean_filename(part.name, source.name)
            suffix_name = source.name
        mime = part.mime or mimetypes.guess_type(suffix_name)[0]
        hint = identify_media(filename or suffix_name, mime, part.type)
        if hint == 4:
            hint = identify_media(suffix_name, mime, part.type)
        return Media(source, filename or "attachment", hint)

    def _parts(self, body, kind):
        result = []
        prefix = ""
        if body.mentions:
            members = dict.fromkeys(body.mentions)
            if kind != "group" or any(not OPENID.fullmatch(member) or
                                      not self.ledger.known_member(body.place_id, member) for member in members):
                raise AgentError("invalid_request", "QQ 点名需要本群已知的成员 OpenID")
            prefix = "".join(f'<qqbot-at-user id="{member}" /> ' for member in members)
            if len(prefix) >= TEXT_LIMIT:
                raise AgentError("invalid_request", "QQ 点名成员过多")
        for part in body.content:
            if part.type != "text":
                if prefix:
                    raise AgentError("invalid_request", "QQ 点名需要首段为文字")
                result.append(part)
                continue
            if not part.text or not part.text.strip():
                continue
            text = part.text
            formatted = bool(MARKDOWN.search(text))
            plain = (render_markdown_plain(text) or text) if formatted else text
            limit = TEXT_LIMIT - len(prefix)
            # Render the entire Markdown document before splitting long fences or links.
            if (self.binding.markdown_support and (formatted or prefix)
                    and len(text) <= limit and len(plain) <= TEXT_LIMIT):
                result.append(Text(plain, prefix + text, bool(prefix)))
            else:
                for chunk in _text_chunks(plain, limit):
                    if chunk.strip():
                        tag = prefix if self.binding.markdown_support else ""
                        result.append(Text(chunk, tag + chunk if tag else None, bool(tag)))
                        prefix = ""
            prefix = ""
        if not result:
            raise AgentError("invalid_request", "QQ 消息内容不能为空")
        return result

    def _reply_fields(self, body):
        place, target = body.place_id, body.reply_to
        if target is not None:
            if not isinstance(target, str):
                target = target.messageId or target.serverId
            target = target.removeprefix(self.channel.id + ":")
            reference = self.ledger.reference(place, target)
            if not reference:
                raise AgentError("invalid_request", "QQ 引用需要本会话已知的消息编号和引用索引")
            context = self.ledger.reply_context(place, target)
            return context.message_id if context else None, reference
        # An available passive credential does not imply a visible quote.
        context = self.ledger.reply_context(place)
        return context.message_id if context else None, None

    @staticmethod
    def _existing(record, fingerprint):
        if record.fingerprint != fingerprint:
            raise AgentError("duplicate", "同一发送编号的内容不一致")
        if record.state == "sent":
            return AdapterSent(channel_message_id=record.message_id)
        if record.state == "failed":
            if record.next_part:
                raise AgentError("duplicate", PARTIAL_FAILURE)
            if record.error_code in FAILURES:
                raise ConfirmedOutcome(*FAILURES[record.error_code])
            raise AgentError("invalid_request", "QQ 发送请求已经失败")
        if record.state in {"sending", "unknown"}:
            raise AgentError("unavailable", UNCONFIRMED, retryable=True)
        return None

    async def send_status(self, snd_id) -> SendStatus:
        record = self.ledger.send_record(snd_id)
        if record and record.state == "sent":
            return SendStatus(state="sent", channel_message_id=record.message_id)
        if record and record.state == "failed" and record.next_part:
            raise AgentError("duplicate", PARTIAL_FAILURE)
        if record and record.state in {"sending", "unknown"}:
            raise AgentError("unavailable", UNCONFIRMED, retryable=True)
        if record and record.next_part:
            raise AgentError("duplicate", "QQ 已发送部分内容，请用原发送编号续发", retryable=True)
        return SendStatus(state="not_seen")

    async def send(self, body: AdapterSend) -> AdapterSent:
        if not self.capabilities().can_send:
            raise AgentError("forbidden", "QQ Bot 渠道未启用发送")
        if not body.snd_id.strip() or body.topic is not None:
            raise AgentError("invalid_request", "QQ Bot 需要发送编号，且不支持话题")
        place = body.place_id
        kind = self._destination(place)
        lock = self._destination_locks[hash(place) % len(self._destination_locks)]
        async with lock:
            return await self._send_locked(kind, body)

    async def _send_locked(self, kind, body):
        snd_id, place = body.snd_id, body.place_id
        fingerprint = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
        record = self.ledger.send_record(snd_id)
        if record:
            sent = self._existing(record, fingerprint)
            if sent:
                return sent
        parts = self._parts(body, kind)
        if not record:
            trigger, reference = self._reply_fields(body)
            self.ledger.submit(snd_id, place, fingerprint, trigger, reference, len(parts))
            record = self.ledger.send_record(snd_id)
        try:
            if record.total_parts is not None and len(parts) != record.total_parts:
                raise AgentError("invalid_request", "QQ 分段计划发生变化")
            for index in range(record.next_part, len(parts)):
                if not isinstance(parts[index], Text):
                    parts[index] = self._media(parts[index])
            return await self._send_parts(kind, snd_id, record, parts)
        except QQBotError as exc:
            if exc.uncertain:
                self.ledger.set_state(snd_id, "unknown")
                raise AgentError("unavailable", UNCONFIRMED, retryable=True) from None
            if not exc.error.retryable:
                self._fail_send(snd_id, exc.key)
            if self.ledger.send_record(snd_id).next_part:
                raise AgentError(exc.error.code, PARTIAL_FAILURE, retryable=True) from None
            raise ConfirmedOutcome(exc.error.code, exc.error.message, exc.error.retryable) from None
        except AgentError as exc:
            self._fail_send(snd_id)
            raise ConfirmedOutcome(exc.error.code, exc.error.message, exc.error.retryable) from None

    def _fail_send(self, snd_id, key=None):
        self.ledger.set_state(snd_id, "failed", key)
        if self.ledger.send_record(snd_id).next_part:
            log.warning("qq_send_partial reason=%s", key or "invalid_remaining_part")
            raise AgentError("duplicate", PARTIAL_FAILURE) from None

    async def _send_parts(self, kind, snd_id, record, parts):
        place = record.place_id
        ttl = (self.config.group_passive_reply_ttl_s if kind == "group"
               else self.config.direct_passive_reply_ttl_s) or self.config.passive_reply_ttl_s
        budget = min(self.config.max_passive_replies, 5 if kind == "group" else 4)
        for index in range(record.next_part, len(parts)):
            part = parts[index]
            if isinstance(part, Media):
                file_info = await self.client.upload_media(
                    kind, place, part.file_type, part.source, part.name,
                    inline_max=self.config.inline_upload_max_bytes, upload_max=self.config.max_upload_bytes,
                )
                payload = {"msg_type": 7, "media": {"file_info": file_info}}
            elif part.markdown:
                payload = {"msg_type": 2, "markdown": {"content": part.markdown}}
            else:
                payload = {"msg_type": 0, "content": part.plain}

            fields = {"msg_seq": index + 1}
            if index == 0 and record.reference:
                fields["message_reference"] = {"message_id": record.reference}
            if record.trigger_id:
                context = self.ledger.reply_context(place, record.trigger_id)
                if context and context.active(self.clock(), ttl) and context.count < budget:
                    fields.update(msg_id=context.message_id, msg_seq=context.count + 1)

            while True:
                try:
                    receipt = await self._attempt(kind, place, snd_id, payload, fields)
                    break
                except QQBotError as exc:
                    if exc.uncertain:
                        raise
                    if fields.get("msg_id") and exc.key == "passive_expired":
                        self.ledger.set_reply_count(place, fields.pop("msg_id"), budget)
                    elif payload["msg_type"] == 2 and exc.fallback:
                        payload = {"msg_type": 0, "content": part.plain}
                    else:
                        raise

            done = index == len(parts) - 1
            applied = payload["msg_type"] == 2 and part.mentions
            self.ledger.confirm(snd_id, place, receipt, datetime.fromtimestamp(self.clock(), timezone.utc),
                                index + 1, done, applied)
            if done:
                return AdapterSent(channel_message_id=receipt.message_id)
        raise QQBotError("unavailable", uncertain=True)

    async def _attempt(self, kind, place, snd_id, payload, fields):
        msg_id, seq = fields.get("msg_id"), fields["msg_seq"]
        # Reserve the sequence before sending. Only definite rejection releases it.
        with self.ledger.transaction():
            self.ledger.set_state(snd_id, "sending")
            if msg_id:
                self.ledger.set_reply_count(place, msg_id, seq)
        try:
            return await self.client.send_message(kind, place, {**payload, **fields})
        except QQBotError as exc:
            if not exc.uncertain:
                with self.ledger.transaction():
                    self.ledger.set_state(snd_id, "ready")
                    if msg_id:
                        self.ledger.set_reply_count(place, msg_id, seq - 1)
            raise
        except asyncio.CancelledError:
            self.ledger.set_state(snd_id, "unknown")
            raise
