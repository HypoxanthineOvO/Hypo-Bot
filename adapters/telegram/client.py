"""Telegram Bot API client. Keep credential-bearing HTTP URLs out of diagnostics."""
import json
import logging
from contextlib import asynccontextmanager
import re
from html.parser import HTMLParser
from pathlib import Path
from time import monotonic
from urllib.parse import quote, urlsplit

from adapters.kit.media import DownloadTooLarge, bounded_content

import httpx

from .diagnostics import elapsed_ms, send_id

TOKEN_PATTERN = re.compile(r"bot[0-9]+(?::|%3a)[A-Za-z0-9_-]+|\b[0-9]+(?::|%3a)[A-Za-z0-9_-]{20,}",
                           re.IGNORECASE)
log = logging.getLogger(__name__)


def redact(value: str) -> str:
    return TOKEN_PATTERN.sub("[已隐藏]", value)


class TokenRedactingFilter(logging.Filter):
    def filter(self, record):
        message = record.getMessage()
        safe = redact(message)
        if safe != message:
            record.msg, record.args = safe, ()
        if record.exc_info:
            exc_text = logging.Formatter().formatException(record.exc_info)
            record.exc_info, record.exc_text = None, redact(exc_text)
        elif record.exc_text:
            record.exc_text = redact(record.exc_text)
        return True


_redacting_filter = TokenRedactingFilter()


def install_redaction():
    # Logger filters are not inherited by child loggers.
    for name in ("httpx", "httpcore", "httpcore.http11", "httpcore.connection", "httpcore.proxy", "httpcore.socks",
                 __name__, *tuple(logging.Logger.manager.loggerDict)):
        if name == __name__ or name.split(".")[0] in {"httpx", "httpcore"}:
            logging.getLogger(name).addFilter(_redacting_filter)


class TelegramError(Exception):
    def __init__(self, message, *, status=None, ambiguous=False, entity_error=False,
                 retry_after=None, not_modified=False, not_found=False, not_editable=False,
                 category="InvalidResponse", api_code=None):
        super().__init__(redact(message))
        self.category = category
        self.api_code = api_code
        self.status = status
        self.ambiguous = ambiguous
        self.entity_error = entity_error
        self.retry_after = retry_after
        self.not_modified = not_modified
        self.not_found = not_found
        self.not_editable = not_editable


def _length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def split_text(text: str, limit=4000) -> list[str]:
    """Preserve the text and prefer paragraph, line, then word boundaries."""
    if limit < 2:
        raise ValueError("Telegram 文本分段长度至少为 2")
    parts = []
    while _length(text) > limit:
        end = min(len(text), limit)
        while _length(text[:end]) > limit:
            end -= 1
        for sep in ("\n\n", "\n", " "):
            boundary = text.rfind(sep, 0, end) + len(sep)
            if boundary >= end // 2 and boundary >= len(sep):
                end = boundary
                break
        parts.append(text[:end])
        text = text[end:]
    if text:
        parts.append(text)
    return parts


class _PlainHTML(HTMLParser):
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
            # Treat malformed declarations as comments so the surrounding text survives.
            return self.parse_bogus_comment(i, report=0)


def _plain_html(text):
    parser = _PlainHTML()
    parser.feed(text)
    parser.close()
    return "".join(parser.parts)


def message_chunks(text, parse_mode=None):
    if parse_mode == "HTML" and _length(text) > 4000:
        # Arbitrary HTML cannot be split at a fixed length without splitting elements.
        text, parse_mode = _plain_html(text), None
    return [(part, parse_mode) for part in split_text(text) if part.strip()]


def media_method(mime):
    media_type = mime.partition(";")[0].strip().lower()
    if media_type in {"image/jpeg", "image/png", "image/webp"}:
        return "send_photo"
    if media_type in {"audio/ogg", "audio/opus", "audio/mpeg", "audio/mp4"}:
        return "send_voice"
    if media_type == "video/mp4":
        return "send_video"
    return "send_document"


class TelegramBotClient:
    def __init__(self, token, proxy_url=None, *, timeout=15.0, transport=None):
        if not isinstance(token, str) or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
            raise TelegramError("缺少有效的 Telegram Bot 令牌")
        install_redaction()
        self._file_url = f"https://api.telegram.org/file/bot{token}/"
        self._options = dict(base_url=f"https://api.telegram.org/bot{token}/", proxy=proxy_url,
                             trust_env=False, timeout=timeout, transport=transport)
        self._active = {}
        self._failures = 0
        self._http = self._new_http()
        install_redaction()

    def _new_http(self):
        try:
            return httpx.AsyncClient(**self._options)
        except (ValueError, ImportError, httpx.HTTPError, httpx.InvalidURL):
            raise TelegramError("Telegram 客户端配置无效") from None

    @asynccontextmanager
    async def _connection(self):
        # No await between choosing the pool and taking a reference, or during a swap.
        http = self._http
        self._active[http] = self._active.get(http, 0) + 1
        try:
            yield http
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            if http is self._http:
                self._failures += 1
                if self._failures >= 3:
                    self._http = self._new_http()
                    self._failures = 0
            detail = str(exc).lower()
            category = type(exc).__name__
            if isinstance(exc, httpx.ConnectError):
                if any(word in detail for word in ("ssl", "tls", "certificate")):
                    category = "TLS"
                elif "refused" in detail:
                    category = "ConnectionRefused"
            log.warning("telegram_connection proxy_enabled=%s error=%s", bool(self._options["proxy"]), category)
            raise TelegramError("无法连接 Telegram", category=category) from None
        except (httpx.HTTPError, TelegramError):
            if http is self._http:
                self._failures = 0
            raise
        else:
            if http is self._http:
                self._failures = 0
        finally:
            self._active[http] -= 1
            if not self._active[http]:
                del self._active[http]
                if http is not self._http:
                    try:
                        await http.aclose()
                    except (httpx.HTTPError, OSError):
                        # Retiring a stale pool must not obscure another request's receipt.
                        log.warning("telegram_connection proxy_enabled=%s error=CloseError", bool(self._options["proxy"]))

    async def _call(self, method, data=None, *, files=None, timeout=None):
        options = {"timeout": timeout} if timeout is not None else {}
        if files:
            options.update(data=data, files=files)
        else:
            options["json"] = data
        started = monotonic()
        http_status = None
        try:
            try:
                async with self._connection() as http:
                    response = await http.post(method, **options)
                http_status = response.status_code
                payload = response.json()
            except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
                raise TelegramError("Telegram 未确认请求结果", ambiguous=True, category=type(exc).__name__) from None
            result = self._result(method, response, payload)
        except TelegramError as exc:
            log.warning("bot_api method=%s snd_id=%s http_status=%s api_code=%s error=%s ambiguous=%s elapsed_ms=%d",
                        method, send_id.get(), http_status, exc.api_code, exc.category, exc.ambiguous, elapsed_ms(started))
            raise
        message_id = result.get("message_id") if isinstance(result, dict) else None
        log.info("bot_api method=%s snd_id=%s http_status=%d message_id=%s updates=%s elapsed_ms=%d",
                 method, send_id.get(), http_status, message_id if type(message_id) is int else None,
                 len(result) if method == "getUpdates" else None, elapsed_ms(started))
        return result

    @staticmethod
    def _result(method, response, payload):
        if not isinstance(payload, dict):
            raise TelegramError("Telegram 返回格式无效", ambiguous=True)
        if not response.is_success or payload.get("ok") is not True:
            status = payload.get("error_code") if response.is_success else response.status_code
            if type(status) is not int:
                status = response.status_code
            description = str(payload.get("description", "")).lower()
            parameters = payload.get("parameters")
            retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
            if status == 400 and any(reason in description for reason in (
                    "message thread not found", "topic_closed", "topic closed", "topic_deleted", "topic not found",
                    "message_thread_invalid", "topic_id_invalid")):
                raise TelegramError("Telegram 话题不存在或已关闭，请核对话题编号", status=400, category="InvalidTopic")
            raise TelegramError("Telegram 拒绝了请求", status=status, category="TelegramAPIError",
                                api_code=payload.get("error_code") if type(payload.get("error_code")) is int else None,
                                ambiguous=status >= 500 or not 400 <= status < 600,
                                entity_error=status == 400 and "can't parse entities" in description,
                                retry_after=retry_after if status == 429 and type(retry_after) is int
                                and retry_after >= 0 else None,
                                not_modified=status == 400 and "message is not modified" in description,
                                not_editable=status == 400 and "message can't be edited" in description,
                                not_found=status == 400 and any(reason in description for reason in (
                                    "message to edit not found", "message can't be edited",
                                    "message to pin not found",
                                    "message to delete not found", "message can't be deleted")))
        if "result" not in payload:
            raise TelegramError("Telegram 响应缺少结果", ambiguous=True)
        result = payload["result"]
        if method == "getUpdates" and not isinstance(result, list):
            raise TelegramError("Telegram 更新列表格式无效")
        if method.startswith("send") and (not isinstance(result, dict) or type(result.get("message_id")) is not int):
            raise TelegramError("Telegram 未返回有效的消息编号", ambiguous=True)
        return result

    async def get_me(self):
        return await self._call("getMe")

    async def get_updates(self, offset, timeout):
        return await self._call("getUpdates", {"offset": offset, "timeout": timeout,
            "allowed_updates": ["message", "callback_query"]}, timeout=httpx.Timeout(timeout + 10, connect=10.0))

    async def get_file(self, file_id: str):
        return await self._call("getFile", {"file_id": file_id})

    async def download_file(self, file_path: str, max_bytes: int = 20 * 1024 * 1024) -> tuple[bytes, str | None]:
        parts = file_path.split("/") if isinstance(file_path, str) else []
        if not parts or any(part in ("", ".", "..") or "\\" in part for part in parts):
            raise TelegramError("Telegram 返回无效的附件路径", status=400)
        url = self._file_url + "/".join(quote(part, safe="") for part in parts)
        try:
            async with self._connection() as http, http.stream(
                    "GET", url, headers={"Accept-Encoding": "identity"}) as response:
                if response.status_code != 200:
                    raise TelegramError("Telegram 附件下载失败", status=response.status_code)
                return await bounded_content(response, max_bytes), response.headers.get("content-type")
        except DownloadTooLarge:
            raise TelegramError("Telegram 附件超过下载大小上限", status=413) from None
        except httpx.InvalidURL:
            raise TelegramError("Telegram 返回无效的附件路径", status=400) from None
        except ValueError:
            raise TelegramError("Telegram 附件响应编码无效", status=502) from None
        except httpx.HTTPError:
            raise TelegramError("Telegram 附件下载失败") from None

    @staticmethod
    def _destination(chat_id, message_thread_id, disable_notification):
        data = {"chat_id": chat_id, "disable_notification": disable_notification}
        if message_thread_id is not None:
            data["message_thread_id"] = message_thread_id
        return data

    async def send_message(self, chat_id, text, *, message_thread_id=None, disable_notification=False,
                           parse_mode=None, reply_to_message_id=None, reply_markup=None):
        data = self._destination(chat_id, message_thread_id, disable_notification)
        if reply_to_message_id is not None:
            data["reply_parameters"] = {"message_id": reply_to_message_id, "allow_sending_without_reply": True}
        return await self._text_call("sendMessage", data, text, parse_mode, reply_markup)

    async def send_rich_message(self, chat_id, rich_message, *, message_thread_id=None,
                                disable_notification=False, reply_markup=None):
        data = self._destination(chat_id, message_thread_id, disable_notification)
        data["rich_message"] = rich_message
        return await self._text_call("sendRichMessage", data, None, None, reply_markup)

    async def edit_message_text(self, chat_id, message_id, text=None, *, parse_mode=None,
                                rich_message=None, reply_markup=None):
        data = {"chat_id": chat_id, "message_id": message_id}
        if rich_message is not None:
            data["rich_message"] = rich_message
            text, parse_mode = None, None
        return await self._text_call("editMessageText", data, text, parse_mode, reply_markup)

    async def pin_chat_message(self, chat_id, message_id):
        return await self._call("pinChatMessage",
                                {"chat_id": chat_id, "message_id": message_id, "disable_notification": True})

    async def _text_call(self, method, data, text, parse_mode, reply_markup):
        if text is not None:
            data["text"] = text
        if reply_markup is not None:
            data["reply_markup"] = reply_markup
        if parse_mode is not None:
            data["parse_mode"] = parse_mode
        try:
            return await self._call(method, data)
        except TelegramError as exc:
            if parse_mode != "HTML" or not exc.entity_error:
                raise
            plain = _plain_html(text)
            if not plain.strip():
                raise
        del data["parse_mode"]
        data["text"] = plain
        return await self._call(method, data)

    async def delete_message(self, chat_id, message_id):
        return await self._call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})

    async def answer_callback_query(self, callback_query_id, text=None, *, show_alert=False):
        data = {"callback_query_id": callback_query_id, "show_alert": show_alert}
        if text is not None:
            data["text"] = text
        return await self._call("answerCallbackQuery", data)

    async def _send_file(self, method, field, chat_id, path, *, name=None, mime=None,
                         message_thread_id=None, disable_notification=False, caption=None, reply_to_message_id=None):
        data = self._destination(chat_id, message_thread_id, disable_notification)
        if caption:
            if _length(caption) > 1024:
                raise TelegramError("Telegram 附件说明过长，请单独发送", status=400)
            data["caption"] = caption
        if reply_to_message_id is not None:
            data["reply_parameters"] = json.dumps({"message_id": reply_to_message_id, "allow_sending_without_reply": True})
        path = Path(path)
        try:
            with path.open("rb") as content:
                return await self._call(method, data, files={field: (name or path.name, content, mime)},
                                        timeout=httpx.Timeout(60.0, connect=10.0))
        except OSError:
            raise TelegramError("无法读取待发送的附件") from None

    async def send_photo(self, chat_id, path, **kwargs):
        return await self._send_file("sendPhoto", "photo", chat_id, path, **kwargs)

    async def send_voice(self, chat_id, path, **kwargs):
        return await self._send_file("sendVoice", "voice", chat_id, path, **kwargs)

    async def send_video(self, chat_id, path, **kwargs):
        return await self._send_file("sendVideo", "video", chat_id, path, **kwargs)

    async def send_document(self, chat_id, path, **kwargs):
        return await self._send_file("sendDocument", "document", chat_id, path, **kwargs)

    async def aclose(self):
        await self._http.aclose()
