"""Deliver a card to Telegram and archive it through Core, with independent receipts."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import fcntl
import hashlib
from html.parser import HTMLParser
from urllib.parse import urlsplit
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4

import httpx
import yaml

from pydantic import BaseModel, Field, StrictInt

from hypo_agent.brand import profile_path
from hypo_agent.config import load
from hypo_agent.schema import AdapterSent, AgentError, OpsEventRequest, OpsEventResponse, TelegramNotifyRequest, now

log = logging.getLogger(__name__)

DEFAULT_LEDGER = "~/.local/share/hypo-agent/ops_notify.db"
DEFAULT_TELEGRAM_ENV = "~/.config/hypo-agent/telegram.env"
DEFAULT_TOPICS = "~/.config/hypo-agent/telegram_topics.json"
DEFAULT_CONFIG = Path("~/.config/hypo-agent")
DEFAULT_CORE_URL = "http://127.0.0.1:18430"
DELIVERY_TIMEOUT = 90
REVIEW_TRANSPORTS = {"adapter_review", "adapter_fresh_review"}
TELEGRAM_UPDATE_FIELDS = {"edit_message_id", "replace_message_id"}
TELEGRAM_UPDATE_EXPIRED = (
    "message not found", "message to edit not found", "message to replace not found",
    "message to delete not found", "message can't be edited", "message is too old",
    "edit time expired", "消息不存在", "找不到原消息", "消息已过期",
)


@dataclass(frozen=True)
class DeliveryResult:
    tg_ok: bool
    core_ok: bool
    tg_message_id: str | None = None
    alerted: bool = False
    tg_required: bool = True

    @property
    def telegram_done(self):
        return self.tg_ok or not self.tg_required

    def complete(self, severity):
        return self.core_ok and self.telegram_done and (severity != "alert" or self.alerted)


def _read_yaml(path):
    try:
        data = yaml.safe_load(path.read_text())
    except FileNotFoundError:
        return {}
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("配置必须是映射")
    return data


def _expired_telegram_update(response):
    try:
        error = response.json()
    except ValueError:
        return False
    if (not isinstance(error, dict) or error.get("retryable", False) is not False
            or error.get("code") not in {"not_found", "invalid_request", "unavailable", "unknown"}):
        return False
    message = error.get("message")
    return isinstance(message, str) and any(reason in message.lower() for reason in TELEGRAM_UPDATE_EXPIRED)


class _Binding(BaseModel):
    """Only settings needed when the local notification endpoint is offline."""
    channel_id: str = "tg"
    token_env_file: str = Field(min_length=1)
    proxy_url: str | None = None
    allowed_chat_ids: list[StrictInt] = Field(min_length=1)
    topics_file: str | None = None
    allow_send: bool = True


def _env_file(path):
    values = {}
    for line in Path(path).expanduser().read_text().splitlines():
        key, sep, value = line.strip().removeprefix("export ").partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key):
            continue
        if value.startswith(("'", '"')):
            end = value.find(value[0], 1)
            if end != -1:
                values[key] = value[1:end]
        else:
            values[key] = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
    return values


class _TelegramError(Exception):
    def __init__(self, *, ambiguous):
        self.ambiguous = ambiguous


class _PlainText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.link = None

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        self.link = None
        href = dict(attrs).get("href") or ""
        if not href or any(c.isspace() or not c.isprintable() or c == "\\" for c in href):
            return
        try:
            url = urlsplit(href)
            if url.scheme in ("https", "http") and url.hostname and url.username is None:
                self.link = (len(self.parts), href)
        except ValueError:
            pass

    def handle_endtag(self, tag):
        if tag == "a" and self.link:
            start, href = self.link
            self.link = None
            if "".join(self.parts[start:]).strip() != href:
                self.parts.append(f"（{href}）")

    def handle_data(self, data):
        self.parts.append(data)

    def parse_marked_section(self, i, report=1):
        try:
            return super().parse_marked_section(i, report)
        except AssertionError:
            return self.parse_bogus_comment(i, report=0)


def _plain(text):
    parser = _PlainText()
    parser.feed(text)
    parser.close()
    return "".join(parser.parts)


def _chunks(text, mode):
    if len(text.encode("utf-16-le")) <= 8000:
        if text.strip():
            yield text, mode
        return
    if mode == "HTML":
        text, mode = _plain(text), None
    while text:
        # Telegram counts UTF-16 units. Never split a surrogate or an HTML tag.
        part = text.encode("utf-16-le")[:8000].decode("utf-16-le", errors="ignore")
        if len(part) < len(text):
            for sep in ("\n\n", "\n", " "):
                head, match, _ = part.rpartition(sep)
                if match and len(head + match) >= len(part) // 2:
                    part = head + match
                    break
        if part.strip():
            yield part, mode
        text = text[len(part):]


class _HideBotURL(logging.Filter):
    def filter(self, record):
        pattern = r"bot[0-9]+(?::|%3a)[A-Za-z0-9_-]+"
        message = record.getMessage()
        safe = re.sub(pattern, "bot[redacted]", message, flags=re.I)
        if safe != message:
            record.msg, record.args = safe, ()
        if record.exc_info:
            detail = logging.Formatter().formatException(record.exc_info)
            record.exc_info, record.exc_text = None, re.sub(pattern, "bot[redacted]", detail, flags=re.I)
        return True


_hide_bot_url = _HideBotURL()


async def _bot_send(http, method, data, *, files=None):
    options = {"data": data, "files": files, "timeout": 60} if files else {"json": data}
    try:
        response = await http.post(method, **options)
        payload = response.json()
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        raise _TelegramError(ambiguous=False) from None
    except (ValueError, httpx.HTTPError, httpx.InvalidURL):
        raise _TelegramError(ambiguous=True) from None
    if not isinstance(payload, dict):
        raise _TelegramError(ambiguous=True)
    if not response.is_success or payload.get("ok") is not True:
        status = payload.get("error_code") if response.is_success else response.status_code
        if (status == 400 and data.get("parse_mode") == "HTML"
                and "can't parse entities" in str(payload.get("description", "")).lower()):
            plain = _plain(data["text"])
            if plain.strip():
                retry = {**data, "text": plain}
                retry.pop("parse_mode")
                return await _bot_send(http, method, retry)
        raise _TelegramError(ambiguous=type(status) is not int or not 400 <= status < 500)
    result = payload.get("result")
    if not isinstance(result, dict) or type(result.get("message_id")) is not int:
        raise _TelegramError(ambiguous=True)
    return str(result["message_id"])


class OpsNotifier:
    def __init__(self, *, config_dir=None, ledger_path=None, env=None, transport=None, bot_transport=None):
        self.env = os.environ if env is None else env
        self.config_dir = Path(config_dir or self.env.get("HYPO_AGENT_CONFIG_DIR")
                               or self.env.get("HYPO_CONFIG_DIR") or DEFAULT_CONFIG).expanduser()
        self.ledger_path = Path(ledger_path or self.env.get("HYPO_OPS_NOTIFY_DB") or DEFAULT_LEDGER).expanduser()
        self.transport, self.bot_transport = transport, bot_transport

    @asynccontextmanager
    async def _ledger(self):
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.ledger_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.05)
            os.fchmod(fd, 0o600)
            db = sqlite3.connect(self.ledger_path, isolation_level=None)
            try:
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS deliveries(
                        dedup_key TEXT PRIMARY KEY, severity TEXT NOT NULL, topic TEXT NOT NULL,
                        tg_ok INTEGER NOT NULL DEFAULT 0, core_ok INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL, tg_message_id TEXT
                    );
                    CREATE TABLE IF NOT EXISTS telegram_attempts(
                        dedup_key TEXT PRIMARY KEY, transport TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS delivery_leases(
                        dedup_key TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at REAL NOT NULL
                    );
                """)
                attempts = {row[1] for row in db.execute("PRAGMA table_info(telegram_attempts)")}
                for field in ("next_part INTEGER NOT NULL DEFAULT 0", "first_id TEXT", "fingerprint TEXT"):
                    if field.split()[0] not in attempts:
                        db.execute(f"ALTER TABLE telegram_attempts ADD COLUMN {field}")
                columns = {row[1] for row in db.execute("PRAGMA table_info(deliveries)")}
                if "tg_message_id" not in columns:
                    db.execute("ALTER TABLE deliveries ADD COLUMN tg_message_id TEXT")
                if "alerted" not in columns:
                    db.execute("ALTER TABLE deliveries ADD COLUMN alerted INTEGER NOT NULL DEFAULT 0")
                if "payload" not in columns:
                    db.execute("ALTER TABLE deliveries ADD COLUMN payload TEXT")
                yield db
            finally:
                db.close()
        finally:
            os.close(fd)

    def _telegram_channel(self):
        override = self.env.get("HYPO_AGENT_CHANNELS_FILE")
        path = Path(override or self.config_dir / "channels.yaml").expanduser()
        if not override and not path.exists() and profile_path(self.config_dir).is_file():
            channels = load(self.config_dir).channels.channels
            return next((c.model_dump() for c in channels if c.id == "tg"), {})
        return next((channel for channel in (_read_yaml(path).get("channels") or [])
                     if isinstance(channel, dict) and channel.get("id") == "tg"), {})

    def _telegram_enabled(self):
        channel = self._telegram_channel()
        if (not channel.get("enabled", True) or channel.get("kind", "real") != "real"
                or channel.get("seen_from") == "owner"):
            return False
        binding = self._telegram_binding()
        if binding is not None:
            return binding.allow_send
        if (channel or self.env.get("HYPO_TELEGRAM_ADAPTER_URL")
                or self.env.get("HYPO_TELEGRAM_ADAPTER_TOKEN") or self.env.get("HYPO_TELEGRAM_ENV_FILE")):
            return True
        path = Path(DEFAULT_TELEGRAM_ENV).expanduser()
        if path.is_file() and _env_file(path).get("TELEGRAM_BOT_TOKEN", "").strip():
            return True
        log.info("未配置 Telegram，系统通知仅归档到 Core")
        return False

    def _telegram_binding(self):
        path = Path(self.env.get("HYPO_TELEGRAM_CONFIG") or self.config_dir / "telegram.yaml").expanduser()
        if not path.exists():
            return None
        raw = _read_yaml(path).get("channels")
        if not isinstance(raw, list):
            raise ValueError("Telegram 渠道配置无效")
        channels = [_Binding.model_validate(item) for item in raw]
        if len({item.channel_id for item in channels}) != len(channels):
            raise ValueError("Telegram 渠道编号不能重复")
        return next((item for item in channels if item.channel_id == "tg"), None)

    def _core_credentials(self):
        path = self.config_dir / "runtime.yaml"
        if not path.exists() and profile_path(self.config_dir).is_file():
            runtime = load(self.config_dir).runtime.model_dump(include={"host", "port", "console_token"})
        else:
            runtime = _read_yaml(path)
        token = self.env.get("HYPO_CONSOLE_TOKEN")
        if not token:
            token_file = self.env.get("HYPO_CONSOLE_TOKEN_FILE")
            if token_file:
                token = Path(token_file).expanduser().read_text().strip()
            elif (default_file := self.config_dir / "console_token").exists():
                token = default_file.read_text().strip()
            else:
                token = str(runtime.get("console_token") or "").strip()
        url = self.env.get("HYPO_AGENT_CORE_URL") or self.env.get("HYPO_CORE_URL")
        if not url:
            host = runtime.get("host") or "127.0.0.1"
            if ":" in host:
                host = f"[{host}]"
            url = f"http://{host}:{runtime['port']}" if "port" in runtime else DEFAULT_CORE_URL
        return url.rstrip("/"), token

    async def _post_core(self, http, request):
        try:
            url, token = self._core_credentials()
            if not token:
                raise ValueError("控制台令牌为空")
            if request.topic_title is None:
                request.topic_title = self._topic_title(request.topic)
            response = await http.post(url + "/v1/console/ops-events",
                headers={"Authorization": f"Bearer {token}"}, json=request.model_dump(mode="json", exclude_none=True))
            response.raise_for_status()
            return OpsEventResponse.model_validate(response.json())
        except httpx.HTTPStatusError as exc:
            log.warning("核心未确认系统通知归档（topic=%s，status=%d）", request.topic, exc.response.status_code)
            return None
        except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, yaml.YAMLError) as exc:
            log.warning("核心未确认系统通知归档（topic=%s，原因=%s）", request.topic, type(exc).__name__)
            return None

    def _topic(self, binding, topic, chat_id=None):
        path = self.env.get("HYPO_TELEGRAM_TOPICS_FILE") or (binding.topics_file if binding else None)
        source = Path(path or DEFAULT_TOPICS).expanduser()
        topics = {}
        if path or source.exists():
            content = json.loads(source.read_text())
            if (not isinstance(content, dict) or type(content.get("chat_id")) is not int
                    or not isinstance(content.get("topics"), dict)
                    or chat_id is not None and chat_id != content["chat_id"]):
                raise ValueError("Telegram 话题配置与直连会话不一致")
            for key, item in content["topics"].items():
                if not isinstance(item, dict):
                    raise ValueError("Telegram 话题配置无效")
                thread, name = item.get("thread_id"), item.get("name")
                if type(thread) is not int or thread <= 0 or thread in topics or not isinstance(name, str):
                    raise ValueError("Telegram 话题配置无效")
                topics[thread] = key, name
        if re.fullmatch("[0-9]+", topic) and int(topic) > 0:
            thread = int(topic)
        else:
            thread, = [key for key, names in topics.items() if topic in names]
        return thread, topics.get(thread, ("", ""))[1].strip() or None

    def _topic_title(self, topic):
        try:
            return self._topic(self._telegram_binding(), topic)[1]
        except (OSError, ValueError, TypeError, yaml.YAMLError):
            return None

    @asynccontextmanager
    async def _bot(self, binding, topic, silent):
        path = (self.env.get("HYPO_TELEGRAM_ENV_FILE") or (binding.token_env_file if binding else None)
                or DEFAULT_TELEGRAM_ENV)
        env = _env_file(path)
        chat_id = int(env.get("TELEGRAM_OWNER_CHAT_ID", binding.allowed_chat_ids[0] if binding else ""))
        if binding is not None and (not binding.allow_send or chat_id != binding.allowed_chat_ids[0]):
            raise ValueError("直连会话与 Telegram 适配器的默认会话不一致")
        thread_id, _ = self._topic(binding, topic.strip(), chat_id)
        token = env.get("TELEGRAM_BOT_TOKEN", "")
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
            raise ValueError("缺少有效的 Telegram Bot 令牌")
        proxy = (binding.proxy_url if binding else None) or env.get("TELEGRAM_PROXY_URL")
        for name in ("httpx", "httpcore", "httpcore.http11", "httpcore.connection", "httpcore.proxy",
                     "httpcore.socks", "httpcore.http2"):
            logging.getLogger(name).addFilter(_hide_bot_url)
        async with httpx.AsyncClient(base_url=f"https://api.telegram.org/bot{token}/", timeout=15,
                                     proxy=proxy, trust_env=False, transport=self.bot_transport) as http:
            yield http, {"chat_id": chat_id, "message_thread_id": thread_id, "disable_notification": silent}

    async def _direct_telegram(self, key, request, binding):
        chunks = list(_chunks(request.text, request.parse_mode))
        if not chunks:
            return None
        async with self._bot(binding, request.topic, request.silent) as (http, target):
            fingerprint = hashlib.sha256(json.dumps([target, chunks, request.reply_markup],
                                                     sort_keys=True).encode()).hexdigest()
            async with self._ledger() as db:
                db.execute("""INSERT OR IGNORE INTO telegram_attempts(dedup_key,transport,fingerprint)
                              VALUES (?,'direct_ready',?)""", (key, fingerprint))
                phase, start, first_id, saved = db.execute(
                    "SELECT transport,next_part,first_id,fingerprint FROM telegram_attempts WHERE dedup_key=?",
                    (key,)).fetchone()
                if phase != "direct_ready" or saved != fingerprint:
                    return None
            for index in range(start, len(chunks)):
                text, mode = chunks[index]
                data = {**target, "text": text}
                if mode:
                    data["parse_mode"] = mode
                if index == 0 and request.reply_markup:
                    data["reply_markup"] = request.reply_markup
                # A crash or read timeout after this claim must never replay the in-flight part.
                async with self._ledger() as db:
                    claimed = db.execute("""UPDATE telegram_attempts SET transport='direct'
                        WHERE dedup_key=? AND transport='direct_ready' AND next_part=?""", (key, index))
                    if not claimed.rowcount:
                        return None
                try:
                    receipt = await _bot_send(http, "sendMessage", data)
                except _TelegramError as exc:
                    if not exc.ambiguous:
                        async with self._ledger() as db:
                            if index == 0:
                                db.execute("DELETE FROM telegram_attempts WHERE dedup_key=?", (key,))
                            else:
                                db.execute("UPDATE telegram_attempts SET transport='direct_ready' WHERE dedup_key=?",
                                           (key,))
                    raise
                first_id = first_id or receipt
                async with self._ledger() as db:
                    db.execute("""UPDATE telegram_attempts SET transport='direct_ready', next_part=?, first_id=?
                                  WHERE dedup_key=?""", (index + 1, first_id, key))
        return first_id

    async def _post_telegram(self, http, key, request, updates):
        async with self._ledger() as db:
            previous = db.execute("SELECT transport FROM telegram_attempts WHERE dedup_key=?", (key,)).fetchone()
        if previous and previous[0] in REVIEW_TRANSPORTS:
            return None
        if previous == ("direct",):
            log.warning("Telegram 直连发送结果未确认")
            return None
        try:
            channel = self._telegram_channel()
            if not channel.get("enabled", True) or channel.get("seen_from") == "owner":
                log.warning("Telegram 渠道未启用发送")
                return None
            if previous == ("direct_ready",):
                return await self._direct_telegram(key, request, self._telegram_binding())
            token = self.env.get("HYPO_TELEGRAM_ADAPTER_TOKEN") or channel.get("token")
            endpoint = self.env.get("HYPO_TELEGRAM_ADAPTER_URL") or channel.get("endpoint")
            if token and endpoint:
                async with self._ledger() as db:
                    db.execute("INSERT OR IGNORE INTO telegram_attempts(dedup_key,transport) VALUES (?,'adapter')", (key,))
                wire = request.model_dump(mode="json", exclude=TELEGRAM_UPDATE_FIELDS)
                while True:
                    if previous == ("adapter_fresh",):
                        wire["snd_id"] = request.snd_id + "_fresh"
                        updates = {}
                    try:
                        response = await http.post(endpoint.rstrip("/") + "/v1/notify",
                            headers={"Authorization": f"Bearer {token}"}, json={**wire, **updates})
                    except (httpx.ConnectError, httpx.ConnectTimeout):
                        if previous:
                            return None
                        async with self._ledger() as db:
                            db.execute("DELETE FROM telegram_attempts WHERE dedup_key=?", (key,))
                        break
                    if updates and not response.is_success and _expired_telegram_update(response):
                        log.warning("Telegram 旧通知已无法更新，改发新消息")
                        # Persist the alternate ID before the send so retries query the same receipt.
                        async with self._ledger() as db:
                            db.execute("UPDATE telegram_attempts SET transport='adapter_fresh' WHERE dedup_key=?", (key,))
                        previous = ("adapter_fresh",)
                        continue
                    response.raise_for_status()
                    return AdapterSent.model_validate(response.json()).channel_message_id or None
            if previous or updates:
                return None
            return await self._direct_telegram(key, request, self._telegram_binding())
        except httpx.HTTPStatusError as exc:
            err_code = ""
            try:
                body = exc.response.json()
                if isinstance(body, dict):
                    error = body.get("error") if isinstance(body.get("error"), dict) else body
                    err_code = error.get("code")
                    # /v1/notify explicitly refuses replay of an uncertain send. Keep
                    # the original ID and missing receipt, even after a restart.
                    if (exc.response.status_code == 503 and err_code == "unavailable"
                            and error.get("retryable") is False):
                        async with self._ledger() as db:
                            db.execute("""UPDATE telegram_attempts SET transport=transport || '_review'
                                          WHERE dedup_key=? AND transport IN ('adapter','adapter_fresh')""", (key,))
                        log.warning("Telegram 通知送达情况需人工核对，已停止自动重试（topic=%s，snd_id=%s）",
                                    request.topic, wire["snd_id"])
                        return None
            except ValueError:
                pass
            log.warning("Telegram 未确认系统通知（topic=%s，status=%d%s）",
                        request.topic, exc.response.status_code, f"，code={err_code}" if err_code else "")
            return None
        except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, KeyError, TypeError, yaml.YAMLError,
                _TelegramError, ImportError, AgentError) as exc:
            log.warning("Telegram 未确认系统通知（topic=%s，原因=%s）", request.topic, type(exc).__name__)
            return None

    async def saved_message(self, key):
        async with self._ledger() as db:
            row = db.execute("SELECT payload FROM deliveries WHERE dedup_key=?", (key,)).fetchone()
            return json.loads(row[0]) if row and row[0] else None

    async def _claim(self, message, owner, *, archive_only):
        key = message["dedup_key"]
        payload = json.dumps(message, ensure_ascii=False)
        while True:
            async with self._ledger() as db:
                db.execute("""INSERT OR IGNORE INTO deliveries(dedup_key,severity,topic,created_at,payload)
                              VALUES (?,?,?,?,?)""",
                           (key, message["severity"], message["topic"], now().isoformat(), payload))
                severity, topic, tg_ok, core_ok, message_id, alerted, saved = db.execute(
                    "SELECT severity,topic,tg_ok,core_ok,tg_message_id,alerted,payload FROM deliveries WHERE dedup_key=?",
                    (key,)).fetchone()
                if (severity, topic) != (message["severity"], message["topic"]):
                    raise AgentError("duplicate", "同一通知编号的级别或话题不一致")
                if saved is None:
                    db.execute("UPDATE deliveries SET payload=? WHERE dedup_key=?", (payload, key))
                    saved = payload
                result = DeliveryResult(bool(tg_ok), bool(core_ok), message_id, bool(alerted), tg_required=not archive_only)
                if result.complete(severity):
                    return result, None
                if core_ok and (severity != "alert" or alerted):
                    attempt = db.execute("SELECT transport FROM telegram_attempts WHERE dedup_key=?", (key,)).fetchone()
                    if attempt and attempt[0] in REVIEW_TRANSPORTS:
                        # Nothing left to dispatch. Do not claim Telegram success.
                        return result, None
                timestamp = time.time()
                claimed = db.execute("""INSERT INTO delivery_leases VALUES (?,?,?)
                    ON CONFLICT(dedup_key) DO UPDATE SET owner=excluded.owner, expires_at=excluded.expires_at
                    WHERE delivery_leases.expires_at <= ?""",
                    (key, owner, timestamp + DELIVERY_TIMEOUT + 30, timestamp))
                if claimed.rowcount:
                    return result, json.loads(saved)
            await asyncio.sleep(.05)

    async def send_photos(self, *, topic, photo_paths, silent=False) -> int:
        sent = 0
        paths = [Path(p).expanduser() for p in (photo_paths or []) if p]
        paths = [p for p in paths if p.is_file()]
        try:
            if not paths or not self._telegram_enabled():
                return 0
            async with self._bot(self._telegram_binding(), topic, silent) as (http, target):
                for path in paths:
                    with path.open("rb") as stream:
                        await _bot_send(http, "sendPhoto", target, files={"photo": (path.name, stream)})
                    sent += 1
        except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, KeyError, TypeError, yaml.YAMLError,
                _TelegramError, ImportError, AgentError):
            log.warning("Telegram 附带原帖截图发送失败")
        return sent

    async def deliver(self, *, severity, topic, dedup_key, html_text, plain_text, source="ops-notify",
                      source_label=None, topic_title=None, edit_message_id: str | None = None,
                      replace_message_id: str | None = None, reply_markup: dict | None = None,
                      archive_only: bool = False, notice=None, silent: bool | None = None,
                      occurred_at=None) -> DeliveryResult:
        core = OpsEventRequest(severity=severity, topic=topic, dedup_key=dedup_key, source=source,
                               source_label=source_label or "系统通知", topic_title=topic_title, text=plain_text,
                               notice=notice, occurred_at=occurred_at)
        key = core.dedup_key
        if edit_message_id is not None and replace_message_id is not None:
            raise ValueError("同一通知只能编辑或替换一条消息")
        message = core.model_dump(mode="json", exclude={"text"}, exclude_none=True)
        message.update(plain_text=core.text, html_text=html_text, edit_message_id=edit_message_id,
                       replace_message_id=replace_message_id, reply_markup=reply_markup, silent=silent)
        try:
            archive_only = archive_only or not self._telegram_enabled()
        except (OSError, ValueError, yaml.YAMLError) as exc:
            # Invalid configuration must not silently disable a requested receipt or prevent Core archival.
            log.warning("无法判断 Telegram 渠道状态（原因=%s）", type(exc).__name__)
        owner = uuid4().hex
        result, saved = await self._claim(message, owner, archive_only=archive_only)
        if saved is None:
            return result
        alerted = result.alerted
        tg_id, tg_ok, core_ok = result.tg_message_id, result.tg_ok, result.core_ok
        try:
            # 两个渠道共享首次登记的版本，包括当时渲染的时间、编辑目标和附件按钮。
            core = OpsEventRequest(text=saved["plain_text"],
                                   **{k: v for k, v in saved.items() if k in OpsEventRequest.model_fields})
            if not archive_only:
                updates = {name: saved[name] for name in TELEGRAM_UPDATE_FIELDS if saved[name] is not None}
                silent = saved["silent"]
                if silent is None:
                    silent = core.severity == "info" or "edit_message_id" in updates
                telegram = TelegramNotifyRequest(snd_id="snd_ops_" + hashlib.sha256(key.encode()).hexdigest(),
                                                 topic=core.topic, text=saved["html_text"],
                                                 reply_markup=saved["reply_markup"], silent=silent)
            async with httpx.AsyncClient(timeout=30.0, trust_env=False, transport=self.transport) as http:
                async def deliver_telegram():
                    nonlocal tg_id, tg_ok
                    if not tg_ok and (receipt := await self._post_telegram(http, key, telegram, updates)):
                        async with self._ledger() as db:
                            db.execute("UPDATE deliveries SET tg_ok=1, tg_message_id=? WHERE dedup_key=?", (receipt, key))
                            db.execute("DELETE FROM telegram_attempts WHERE dedup_key=?", (key,))
                        tg_id, tg_ok = receipt, True

                async def deliver_core():
                    nonlocal core_ok, alerted
                    if core_ok and (core.severity != "alert" or alerted):
                        return
                    receipt = await self._post_core(http, core)
                    if receipt is not None:
                        async with self._ledger() as db:
                            db.execute("UPDATE deliveries SET core_ok=1, alerted=? WHERE dedup_key=?", (receipt.alerted, key))
                        core_ok, alerted = True, receipt.alerted

                try:
                    async with asyncio.timeout(DELIVERY_TIMEOUT), asyncio.TaskGroup() as group:
                        if not archive_only:
                            group.create_task(deliver_telegram())
                        group.create_task(deliver_core())
                except TimeoutError:
                    log.warning("系统通知投递超过时限")
            return DeliveryResult(tg_ok=tg_ok, core_ok=core_ok, tg_message_id=tg_id, alerted=alerted,
                                  tg_required=not archive_only)
        finally:
            async with self._ledger() as db:
                db.execute("DELETE FROM delivery_leases WHERE dedup_key=? AND owner=?", (key, owner))
