"""HTTP client for QQ Bot API v2. Upstream bodies never enter logs or errors."""
import asyncio
import base64
import hashlib
import logging
import math
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from urllib.parse import quote

import httpx

from adapters.kit.media import thread_io
from pydantic import SecretStr

from hypo_agent.schema import AgentError

from .config import INLINE_MAX_BYTES, UPLOAD_MAX_BYTES

log = logging.getLogger(__name__)
API_BASE = "https://api.bot.qq.com"
TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
MD5_PREFIX_BYTES = 10_002_432
MARKDOWN_CODES = {304011, 304014, 40034012, 40034090}
PASSIVE_REJECTION_CODES = {304027, 304103, 40034005, 40034128}
NO_FALLBACK_CODES = {304026, 304028, 40034006, 40034024, 40034025, 40034100, 40034105, 40054005}
BUSINESS_CODES = MARKDOWN_CODES | PASSIVE_REJECTION_CODES | NO_FALLBACK_CODES | {40093001, 40093002}
PROACTIVE_DENIED = (
    "QQ 群主动发送未开启（40034105 无权限），请群主在群内开启机器人主动消息权限，"
    "或在被动回复窗口内 @ 机器人触发。"
)
FAILURES = {
    "proactive_denied": ("forbidden", PROACTIVE_DENIED),
    "passive_expired": ("invalid_request", "QQ 被动回复凭据已失效，请重新触发机器人"),
    "upload_daily_limit": ("rate_limited", "QQ 富媒体上传已达到当日额度（40093002）"),
    "file_too_large": ("invalid_request", "QQ 富媒体文件超过上传大小上限"),
    "invalid_file": ("invalid_request", "QQ 富媒体文件不可读或已发生变化"),
    "forbidden": ("forbidden", "QQ 平台拒绝此操作"),
    "invalid_request": ("invalid_request", "QQ 平台拒绝此请求"),
    "not_found": ("not_found", "QQ 平台未找到目标资源"),
}


class QQBotError(AgentError):
    def __init__(self, key, *, status=None, biz_code=None, uncertain=False, fallback=False, delay=None):
        fields = FAILURES.get(key)
        if fields is None:
            fields = {
                "auth": ("unavailable", "QQ Bot 鉴权失败"),
                "rate_limited": ("rate_limited", "QQ 平台暂时限制请求频率"),
                "timeout": ("timeout", "QQ 平台请求超时"),
                "unavailable": ("unavailable", "QQ 平台暂不可用"),
            }[key]
        super().__init__(*fields, retryable=key not in FAILURES)
        self.key, self.status, self.biz_code = key, status, biz_code
        self.uncertain, self.fallback, self.delay = uncertain, fallback, delay


def _api_error(status: int, data: dict, *, message: bool, passive: bool) -> QQBotError | None:
    codes = []
    for name in ("biz_code", "code", "err_code", "retcode"):
        with suppress(TypeError, ValueError, OverflowError):
            if code := int(data.get(name, 0)):
                codes.append(code)
    code = next((item for item in codes if item in BUSINESS_CODES), codes[0] if codes else None)
    if 200 <= status < 300 and code is None:
        return None
    # Delivery ambiguity and explicit denials override any fallback hint.
    if message and (status == 408 or status >= 500 or 40054005 in codes):
        return QQBotError("timeout" if status == 408 else "unavailable",
                          status=status, biz_code=code, uncertain=True)
    detail = " ".join(str(data.get(key, ""))[:512] for key in ("message", "msg", "err_msg")).lower()
    fallback = False
    if 40034105 in codes:
        key = "proactive_denied"
    elif 40093002 in codes:
        key = "upload_daily_limit"
    elif status == 429 or 40034100 in codes:
        key = "rate_limited"
    elif not NO_FALLBACK_CODES.isdisjoint(codes):
        key = "invalid_request"
    elif status == 401 or code in {11244, 40001, 40101} or (
        code is None and any(word in detail for word in (
            "access_token", "access token", "token expired", "invalid token",
            "invalid authorization", "invalid credentials", "鉴权",
        ))
    ):
        key = "auth"
    elif passive and code in PASSIVE_REJECTION_CODES:
        key = "passive_expired"
    elif status == 413 or any(word in detail for word in ("file too large", "文件过大", "文件大小超过")):
        key = "file_too_large"
    elif status == 408:
        key = "timeout"
    elif status >= 500 or code == 40093001:
        key = "unavailable"
    else:
        key = {403: "forbidden", 404: "not_found"}.get(status, "invalid_request")
        fallback = message and code in MARKDOWN_CODES
    nested = data.get("data")
    delay = data.get("delay", nested.get("delay") if isinstance(nested, dict) else None)
    return QQBotError(key, status=status, biz_code=code, fallback=fallback, delay=delay)


@dataclass(frozen=True)
class MessageReceipt:
    message_id: str
    ref_idx: str | None = None


@dataclass(frozen=True)
class UploadPart:
    index: int
    url: str
    length: int


def _file_hashes(stream: BinaryIO, size: int) -> dict:
    md5, sha1, prefix = hashlib.md5(), hashlib.sha1(), hashlib.md5()
    offset = 0
    while chunk := stream.read(64 * 1024):
        offset += len(chunk)
        if offset > size:
            raise QQBotError("invalid_file")
        md5.update(chunk)
        sha1.update(chunk)
        remaining = MD5_PREFIX_BYTES - (offset - len(chunk))
        if remaining > 0:
            prefix.update(chunk[:remaining])
    if offset != size:
        raise QQBotError("invalid_file")
    stream.seek(0)
    return {"md5": md5.hexdigest(), "sha1": sha1.hexdigest(), "md5_10m": prefix.hexdigest()}


def _inline_data(stream, size):
    content = stream.read(size + 1)
    if len(content) != size:
        raise QQBotError("invalid_file")
    return base64.b64encode(content).decode("ascii")


def _read_upload_block(stream, length, digest):
    chunk = stream.read(min(length, 64 * 1024))
    if not chunk:
        raise QQBotError("invalid_file")
    digest.update(chunk)
    return chunk


def _seconds(value, default):
    with suppress(TypeError, ValueError, OverflowError):
        seconds = float(value)
        if math.isfinite(seconds) and seconds > 0:
            return min(seconds, 600)
    return default


def _upload_plan(data: dict, size: int) -> tuple[str, list[UploadPart], float, float]:
    try:
        if isinstance(data.get("upload_config"), dict):
            data = {**data, **data["upload_config"]}
        upload_id = data["upload_id"]
        block_size = int(data["block_size"])
        parts = data.get("parts") or data["part_list"]
        if block_size < 1 or not isinstance(upload_id, str) or not upload_id or not isinstance(parts, list):
            raise ValueError
        if len(parts) != (size + block_size - 1) // block_size or not parts:
            raise ValueError
        indexed = sorted(((int(item.get("part_index", item.get("index"))), item)
                          for item in parts), key=lambda pair: pair[0])
        first = indexed[0][0]
        if first not in (0, 1):
            raise ValueError
        result = []
        for offset, (index, entry) in enumerate(indexed):
            remaining = size - (index - first) * block_size
            length = min(int(entry.get("block_size", block_size)), remaining)
            url = httpx.URL(entry.get("presigned_url") or entry["url"])
            if (url.scheme != "https" or not url.host or url.userinfo or index != first + offset
                    or length != min(block_size, remaining) or length <= 0):
                raise ValueError
            result.append(UploadPart(index, str(url), length))
        return upload_id, result, _seconds(data.get("retry_timeout"), 120), _seconds(data.get("delay"), 1)
    except (KeyError, AttributeError, httpx.InvalidURL, OverflowError, TypeError, ValueError):
        raise QQBotError("unavailable") from None


class QQBotClient:
    def __init__(self, app_id: str, client_secret: SecretStr, *, api_base=API_BASE,
                 token_url=TOKEN_URL, transport=None, clock=time.monotonic):
        self.app_id, self._client_secret = app_id, client_secret
        self.api_base, self.token_url = api_base.rstrip("/"), token_url
        self.http = httpx.AsyncClient(timeout=30, trust_env=False, transport=transport,
                                      headers={"Accept": "application/json", "User-Agent": "Hypo-Agent QQ Bot"})
        # CDN requests pin the resolved address and use the original hostname for TLS.
        # A connection to a shared CDN IP must never be reused for a different host.
        self.attachment_http = httpx.AsyncClient(trust_env=False, transport=transport,
                                                limits=httpx.Limits(max_keepalive_connections=0))
        self.clock = clock
        self._token_lock = asyncio.Lock()
        self._access_token = ""
        self._refresh_at = 0.0

    async def aclose(self):
        await self.http.aclose()
        await self.attachment_http.aclose()

    def invalidate_token(self, token=None):
        if token is None or token == self._access_token:
            self._refresh_at = 0.0

    async def run_token_refresh(self):
        backoff = 1
        while True:
            try:
                await self.access_token()
            except QQBotError as exc:
                if backoff == 1:
                    log.warning("QQ Bot 令牌刷新失败（%s）", exc.key)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
            else:
                backoff = 1
                await asyncio.sleep(max(0.1, self._refresh_at - self.clock()))

    async def access_token(self) -> str:
        async with self._token_lock:
            if self._access_token and self.clock() < self._refresh_at:
                return self._access_token
            requested_at = self.clock()
            data = await self._json("POST", self.token_url, json={
                "appId": self.app_id, "clientSecret": self._client_secret.get_secret_value(),
            })
            token = data.get("access_token")
            try:
                lifetime = int(data["expires_in"])
            except (TypeError, ValueError, OverflowError, KeyError):
                lifetime = 0
            if (not isinstance(token, str) or not token or not token.isascii()
                    or not token.isprintable() or any(char.isspace() for char in token) or lifetime <= 0):
                raise QQBotError("auth")
            self._access_token = token
            self._refresh_at = requested_at + lifetime - min(60, lifetime / 5)
            return token

    async def _json(self, method, url, *, message=False, passive=False, **kwargs) -> dict:
        try:
            response = await self.http.request(method, url, **kwargs)
        except (httpx.ConnectTimeout, httpx.PoolTimeout):
            raise QQBotError("timeout") from None
        except httpx.ConnectError:
            raise QQBotError("unavailable") from None
        except httpx.TimeoutException:
            raise QQBotError("timeout", uncertain=message) from None
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            raise QQBotError("unavailable", uncertain=message) from None
        try:
            data = response.json() if response.content else {}
        except ValueError:
            data = None
        error = _api_error(response.status_code, data if isinstance(data, dict) else {},
                           message=message, passive=passive)
        if error:
            raise error
        if not isinstance(data, dict):
            raise QQBotError("unavailable", uncertain=message)
        return data["data"] if isinstance(data.get("data"), dict) else data

    async def _api(self, method, path, *, body=None, message=False, timeout=30) -> dict:
        token = await self.access_token()
        for attempt in range(2):
            try:
                return await self._json(
                    method, self.api_base + path, json=body, timeout=timeout,
                    headers={"Authorization": f"QQBot {token}"},
                    message=message, passive=message and "msg_id" in body,
                )
            except QQBotError as exc:
                if exc.key != "auth" or exc.uncertain or attempt:
                    raise
                self.invalidate_token(token)
                token = await self.access_token()

    async def get_gateway(self) -> str:
        data = await self._api("GET", "/gateway")
        url = data.get("url")
        if not isinstance(url, str):
            raise QQBotError("unavailable")
        return url

    async def get_me(self) -> dict:
        return await self._api("GET", "/users/@me")

    async def get_group_bot_state(self, group_openid) -> dict:
        return await self._api("GET", f"/v2/groups/{group_openid}/bot_state")

    async def get_group_info(self, group_openid) -> dict:
        return await self._api("GET", f"/v2/groups/{group_openid}/info")

    async def get_user_info(self, user_openid) -> dict:
        return await self._api("GET", f"/v2/users/{user_openid}/info")

    async def recall_message(self, kind, target, message_id):
        if message_id in (".", ".."):
            raise QQBotError("invalid_request")
        path = self._target_path(kind, target) + "/messages/" + quote(message_id, safe="")
        await self._api("DELETE", path)

    async def send_message(self, kind, target, body) -> MessageReceipt:
        path = self._target_path(kind, target)
        data = await self._api("POST", path + "/messages", body=body, message=True)
        message_id = data.get("id")
        if not isinstance(message_id, str) or not message_id:
            raise QQBotError("unavailable", uncertain=True)
        ext = data.get("ext_info")
        ref = ext.get("ref_idx") if isinstance(ext, dict) else None
        index = str(ref).strip() if type(ref) in (str, int) else ""
        return MessageReceipt(message_id, index or None)

    @staticmethod
    def _target_path(kind, target):
        return f"/v2/{'groups' if kind == 'group' else 'users'}/{target}"

    async def upload_media(self, kind, target, file_type, source, name, *,
                           inline_max=INLINE_MAX_BYTES, upload_max=UPLOAD_MAX_BYTES) -> str:
        path = self._target_path(kind, target)
        body = {"file_type": file_type, "srv_send_msg": False}
        if isinstance(source, str):
            result = await self._api("POST", path + "/files", body={**body, "url": source}, timeout=120)
        else:
            try:
                result = await self._upload_local(path, body, Path(source), name, inline_max, upload_max)
            except OSError:
                raise QQBotError("invalid_file") from None
        info = result.get("file_info")
        if not isinstance(info, str) or not info:
            raise QQBotError("unavailable")
        return info

    async def _upload_local(self, path, body, source, name, inline_max, upload_max):
        # Keep the descriptor open so replacing the path cannot mix versions.
        with source.open("rb") as stream:
            size = await thread_io(stream.seek, 0, 2)
            await thread_io(stream.seek, 0)
            if size > upload_max:
                raise QQBotError("file_too_large")
            if size <= min(inline_max, INLINE_MAX_BYTES):
                data = await thread_io(_inline_data, stream, size)
                return await self._api("POST", path + "/files", body={
                    **body, "file_name": name, "file_data": data,
                }, timeout=120)
            return await self._upload_chunks(path, stream, size, body["file_type"], name)

    async def _upload_chunks(self, path, stream, size, file_type, name):
        hashes = await thread_io(_file_hashes, stream, size)
        data = await self._api("POST", path + "/upload_prepare", body={
            "file_type": file_type, "file_name": name, "file_size": str(size), **hashes,
        }, timeout=120)
        upload_id, parts, retry_timeout, delay = _upload_plan(data, size)
        offset = 0
        for part in parts:
            md5 = await self._put_part(part, stream, offset)
            await self._finish_part(path, {
                "upload_id": upload_id, "part_index": part.index,
                "block_size": str(part.length), "md5": md5,
            }, retry_timeout, delay)
            offset += part.length
        return await self._api("POST", path + "/files",
                               body={"upload_id": upload_id, "srv_send_msg": False}, timeout=120)

    async def _put_part(self, part, stream, offset):
        for attempt in range(3):
            await thread_io(stream.seek, offset)
            digest = hashlib.md5()
            remaining = part.length

            async def blocks():
                nonlocal remaining
                while remaining:
                    chunk = await thread_io(_read_upload_block, stream, remaining, digest)
                    remaining -= len(chunk)
                    yield chunk

            try:
                response = await self.http.put(part.url, content=blocks(), timeout=300,
                                               headers={"Content-Length": str(part.length)})
                if response.is_success and remaining == 0:
                    return digest.hexdigest()
                if response.status_code < 500 and response.status_code not in {408, 429}:
                    break
            except (httpx.HTTPError, httpx.InvalidURL, ValueError):
                pass
            if attempt < 2:
                await asyncio.sleep(2 ** attempt)
        raise QQBotError("unavailable")

    async def _finish_part(self, path, body, retry_timeout, delay):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + retry_timeout
        while True:
            try:
                await self._api("POST", path + "/upload_part_finish", body=body,
                                timeout=min(120, max(0.01, deadline - loop.time())))
                return
            except QQBotError as exc:
                if exc.biz_code != 40093001 or deadline - loop.time() <= 0:
                    raise
                await asyncio.sleep(min(_seconds(exc.delay, delay), max(0, deadline - loop.time())))
                if loop.time() >= deadline:
                    raise
