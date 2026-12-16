"""读取客户端允许 GET 和精确匹配的名称解析、媒体拉取 POST。发送另用独立客户端。"""
import json
import logging
import re
from contextlib import asynccontextmanager
from urllib.parse import quote

import httpx
from pydantic.alias_generators import to_camel
from adapters.kit import media
from hypo_agent.schema import AgentError

log = logging.getLogger("adapters.wechat")

# 在 Hypo-WeChat 上有写效果或属于发送路径的接口。
FORBIDDEN_PATHS = re.compile(r"/(send-tasks|consumers|webhooks|resolve-target)(/|$)")
RESOLVE_PATH = re.compile(r"/v1/accounts/[^/]+/resolve-target")
TRANSFER_PATH = re.compile(r"/v1/accounts/[^/]+/messages/[^/]+/media-transfers")
ACTION_PATH = re.compile(r"/v1/accounts/([^/]+)/(?:forwards|messages/[^/]+/recall)")
TYPING_PATH = re.compile(r"/v1/accounts/([^/]+)/conversations/[^/]+/typing")
SEND_CREATE_PATH = re.compile(r"^/v1/accounts/([^/]+)/send-tasks$")
OPERATION_PATH = re.compile(r"/v1/accounts/([^/]+)/operations/[^/]+")
SEND_STATUS_PATH = re.compile(r"^/v1/send-tasks/([^/]+)$")
CONTACT_ACCEPT_PATH = re.compile(r"^/v1/accounts/([^/]+)/contact-requests/[^/]+/accept$")
MOMENT_PATHS = {
    "POST": re.compile(r"moments(?:/[^/]+/comments)?|moment-notices/read"),
    "PUT": re.compile(r"moments/[^/]+/like"),
    "DELETE": re.compile(r"moments/[^/]+(?:/like|/comments/[^/]+)?"),
}
SOCIAL_PATHS = {
    "GET": re.compile(r"contacts/[^/]+|avatars/[^/]+|contact-labels|conversations/[^/]+|"
                      r"groups(?:/[^/]+(?:/qr-code|/members/[^/]+)?)?"),
    "POST": re.compile(r"contacts/(?:search|lookup)|contact-requests|(?:contacts|avatars)/[^/]+/refresh|"
                       r"contact-labels(?:/refresh)?|groups(?:/[^/]+/(?:refresh|members(?:/refresh)?|leave))?|"
                       r"conversations/[^/]+/read-state"),
    "PATCH": re.compile(r"(?:contacts|contact-labels|groups)/[^/]+"),
    "PUT": re.compile(r"groups/[^/]+/(?:my-name|announcement)|conversations/[^/]+/(?:pin|notifications|fold)"),
    "DELETE": re.compile(r"(?:contacts|contact-labels)/[^/]+|groups/[^/]+/(?:members|announcement)"),
}
STICKER_PATHS = {
    "GET": re.compile(r"jobs/[^/]+|stickers/(?:saved(?:/[^/]+)?|packs(?:/[^/]+(?:/stickers(?:/[^/]+)?)?)?)|media/[^/]+(?:/content)?"),
    "POST": re.compile(r"stickers/(?:saved|sync|downloads)"),
    "PATCH": re.compile(r"stickers/saved/[^/]+"),
    "DELETE": re.compile(r"stickers/saved/[^/]+"),
}
OWNER_ACCOUNT = "wechat-local"
SECRET_QUERY = re.compile(r"(?i)\b(token|access_token|api_key|key|secret|password|auth)=([^&\s]+)")


def redact(text) -> str:
    """去掉 URL 查询串和文本里形如 token=… 的值，以及 Bearer 令牌。"""
    text = SECRET_QUERY.sub(lambda m: m.group(1) + "=***", str(text))
    return re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+", "Bearer ***", text)


class RedactingFilter(logging.Filter):
    def filter(self, record):
        # 先格式化再脱敏：令牌可能藏在参数里，也可能在拼好的 URL 里。
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        record.msg, record.args = redact(message), None
        return True


def quiet_http_logs():
    """httpx/httpcore 默认会在 INFO 打出完整 URL；调到 WARNING，并给剩余日志脱敏。"""
    for name in ("httpx", "httpcore"):
        logger = logging.getLogger(name)
        logger.setLevel(logging.WARNING)
        if not any(isinstance(f, RedactingFilter) for f in logger.filters):
            logger.addFilter(RedactingFilter())
    if not any(isinstance(f, RedactingFilter) for f in log.filters):
        log.addFilter(RedactingFilter())


class ReadOnlyTransport(httpx.AsyncBaseTransport):
    """包住真实传输；写请求在这里被拦下，计数供测试和健康检查核对。"""
    def __init__(self, inner: httpx.AsyncBaseTransport | None = None):
        self.inner = inner or httpx.AsyncHTTPTransport()
        self.blocked = 0

    async def handle_async_request(self, request):
        if request.method == "POST" and (RESOLVE_PATH.fullmatch(request.url.path) or TRANSFER_PATH.fullmatch(request.url.path)):
            return await self.inner.handle_async_request(request)
        if request.method != "GET" or FORBIDDEN_PATHS.search(request.url.path):
            self.blocked += 1
            raise AgentError("forbidden", "微信适配器只读，拒绝向 Hypo-WeChat 发出写请求")
        return await self.inner.handle_async_request(request)

    async def aclose(self):
        await self.inner.aclose()


class SendOnlyTransport(httpx.AsyncBaseTransport):
    """发送端只允许助手号的发送操作和任务查询。"""
    def __init__(self, inner: httpx.AsyncBaseTransport | None = None):
        self.inner = inner or httpx.AsyncHTTPTransport()
        self.blocked = 0

    async def handle_async_request(self, request):
        path = request.url.path
        routes = (STICKER_PATHS.get(request.method), SOCIAL_PATHS.get(request.method),
                  MOMENT_PATHS.get(request.method))
        account_path = re.fullmatch(r"/v1/accounts/([^/]+)/(.+)", path)
        if (account_path and account_path[1] != OWNER_ACCOUNT
                and any(route and route.fullmatch(account_path[2]) for route in routes)):
            return await self.inner.handle_async_request(request)
        if request.method == "PUT" and (match := TYPING_PATH.fullmatch(path)):
            if match.group(1) != OWNER_ACCOUNT:
                return await self.inner.handle_async_request(request)
        elif request.method == "POST" and (match := SEND_CREATE_PATH.match(path) or CONTACT_ACCEPT_PATH.match(path)
                                            or ACTION_PATH.fullmatch(path)):
            if match.group(1) != OWNER_ACCOUNT:
                return await self.inner.handle_async_request(request)
        elif request.method == "GET":
            operation = OPERATION_PATH.fullmatch(path)
            if SEND_STATUS_PATH.fullmatch(path) or (operation and operation.group(1) != OWNER_ACCOUNT):
                return await self.inner.handle_async_request(request)
        self.blocked += 1
        raise AgentError("forbidden", "微信发送通道仅允许助手号的已登记操作")

    async def aclose(self):
        await self.inner.aclose()


class SourceError(Exception):
    def __init__(self, code, message, status=None, details=None, *, reason=None):
        self.code, self.status, self.details = code, status, details or {}
        self.reason = reason
        super().__init__(message)


class DownloadTooLarge(SourceError):
    def __init__(self, size, limit, *, streaming=False):
        amount = "已接收至少" if streaming else "文件大小"
        super().__init__("oversized", f"附件超过下载大小上限（{amount} {size} 字节，上限 {limit} 字节）")


def path_id(value):
    if not isinstance(value, str) or not value or value in {".", ".."} or "/" in value or "\\" in value:
        raise SourceError("invalid_id", "Hypo-WeChat 标识无效")
    return quote(value, safe="")


async def _request_json(http: httpx.AsyncClient, method: str, path: str, **kwargs):
    try:
        response = await http.request(method, path, **kwargs)
    except httpx.TimeoutException as exc:
        raise SourceError("timeout", f"Hypo-WeChat 请求超时：{type(exc).__name__}") from None
    except httpx.HTTPError as exc:
        raise SourceError("unreachable", f"Hypo-WeChat 不可达：{type(exc).__name__}") from None
    if response.status_code >= 400:
        try:
            body = response.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        raise SourceError(body.get("code") or "http_error", body.get("message") or "请求失败",
                          response.status_code, body.get("details"))
    try:
        return response.json()
    except ValueError:
        # 200 但不是 JSON（代理错误页之类）：按失败处理，不让异常冒到循环外。
        raise SourceError("invalid_response", "Hypo-WeChat 返回的不是 JSON", response.status_code,
                          reason="non_json") from None


async def _operation_status(http, account, operation_id):
    path = f"/v1/accounts/{path_id(account)}/operations/{path_id(operation_id)}"
    data = await _request_json(http, "GET", path)
    if not isinstance(data, dict) or str(data.get("operationId") or data.get("id") or "") != operation_id:
        raise SourceError("invalid_response", "Hypo-WeChat 返回的操作状态无效")
    return data


class _MediaDownload:
    @asynccontextmanager
    async def _media_response(self, path, max_bytes, **kwargs):
        try:
            async with self.http.stream("GET", path, headers={"Accept-Encoding": "identity"}, **kwargs) as response:
                if response.status_code != 200:
                    code, details = "http_error", None
                    if response.status_code == 409:
                        try:
                            body = bytearray()
                            async for chunk in response.aiter_bytes(chunk_size=4096):
                                if len(body) + len(chunk) > 4096:
                                    break
                                body.extend(chunk)
                            error = json.loads(body)
                            if isinstance(error, dict):
                                code, details = error.get("code") or code, error.get("details")
                        except (UnicodeError, ValueError):
                            pass
                    raise SourceError(code, "Hypo-WeChat 附件下载失败", response.status_code, details)
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise SourceError("invalid_response", "附件下载返回了不支持的传输编码")
                yield response
        except media.DownloadTooLarge as exc:
            size = exc.size
            if isinstance(size, str) and len(size) > 20:
                size = "超过 20 位数"
            raise DownloadTooLarge(size, max_bytes, streaming=exc.streaming) from None
        except httpx.HTTPError as exc:
            raise SourceError("unreachable", f"Hypo-WeChat 附件下载失败：{type(exc).__name__}") from None

    async def _download(self, path, max_bytes, *, metadata_header="x-wechat-image-quality", **kwargs):
        async with self._media_response(path, max_bytes, **kwargs) as response:
            content = await media.bounded_content(response, max_bytes, mutable=True)
            return content, response.headers.get("content-type"), response.headers.get(metadata_header)


class HypoWechatSource(_MediaDownload):
    def __init__(self, url, token, timeout=10.0, transport=None):
        self.url = url.rstrip("/")
        self.transport = ReadOnlyTransport(transport)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.http = httpx.AsyncClient(base_url=self.url, headers=headers, timeout=timeout,
                                      transport=self.transport, follow_redirects=False, trust_env=False)
        self.has_token = bool(token)

    async def get(self, path, **params):
        params = {k: v for k, v in params.items() if v is not None}
        timeout = self.http.timeout
        if re.fullmatch(r"/v1/accounts/[^/]+/(?:messages|moments)/[^/]+/article", path):
            timeout = httpx.Timeout(timeout)
            if timeout.read is not None:
                timeout.read = max(timeout.read, 45.0)
        return await _request_json(self.http, "GET", path, params=params, timeout=timeout)

    async def accounts(self):
        body = await self.get("/v1/accounts")
        if not isinstance(body, dict) or not isinstance(body.get("items"), list):
            raise SourceError("invalid_response", "Hypo-WeChat 返回的账号快照无效")
        return {item["id"]: item for item in body["items"] if isinstance(item, dict) and item.get("id")}

    async def moment_media(self, account, moment_id, index, variant, max_bytes):
        path = f"/v1/accounts/{path_id(account)}/moments/{path_id(moment_id)}/media/{index}/content"
        return await self._download(path, max_bytes, params={"variant": variant})

    async def article(self, account, message_id):
        return await self.get(f"/v1/accounts/{path_id(account)}/messages/{path_id(message_id)}/article")

    async def transfer(self, account, message_id, quality, asset_id=None):
        body = {"quality": quality}
        if asset_id:
            body["assetId"] = asset_id
        return await _request_json(self.http, "POST",
            f"/v1/accounts/{path_id(account)}/messages/{path_id(message_id)}/media-transfers", json=body)

    async def job(self, account, job_id):
        return await self.get(f"/v1/accounts/{path_id(account)}/jobs/{path_id(job_id)}")

    async def message(self, account, message_id):
        return await self.get(f"/v1/accounts/{path_id(account)}/messages/{path_id(message_id)}")

    async def messages(self, account, conversation_id, *, limit=50, cursor=None, query=None):
        return await self.get(f"/v1/accounts/{path_id(account)}/messages", conversationId=conversation_id,
                              limit=limit, cursor=cursor, query=query)

    async def search(self, account, conversation_id, *, q, limit=50, cursor=None):
        return await self.get(f"/v1/accounts/{path_id(account)}/search", conversationId=conversation_id,
                              limit=limit, cursor=cursor, q=q)

    async def context(self, account, message_id, *, before=5, after=5):
        return await self.get(f"/v1/accounts/{path_id(account)}/messages/{path_id(message_id)}/context",
                              before=before, after=after)

    async def contacts(self, account, *, limit=50, cursor=None, query=None):
        return await self.get(f"/v1/accounts/{path_id(account)}/contacts", limit=limit, cursor=cursor, query=query)

    async def conversations(self, account, *, limit=50, cursor=None, query=None):
        return await self.get(f"/v1/accounts/{path_id(account)}/conversations", limit=limit, cursor=cursor, query=query)

    async def members(self, account, conversation_id, *, limit=50, cursor=None):
        return await self.get(f"/v1/accounts/{path_id(account)}/conversations/{path_id(conversation_id)}/members",
                              limit=limit, cursor=cursor)

    async def resolve_target(self, account, name):
        return await _request_json(self.http, "POST", f"/v1/accounts/{path_id(account)}/resolve-target",
                                   json={"name": name})

    async def asset(self, account, asset_id):
        return await self.get(f"/v1/accounts/{path_id(account)}/attachments/{path_id(asset_id)}")

    async def events(self, after, limit):
        return await self.get("/v1/events", after=str(after), limit=limit)

    async def list_attachments(self, account, message_id):
        data = await self.get(f"/v1/accounts/{path_id(account)}/messages/{path_id(message_id)}/attachments")
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise SourceError("invalid_response", "Hypo-WeChat 返回的附件列表无效")
        return data["items"]

    async def list_messages(self, account, conversation_id, limit=10):
        data = await self.messages(account, conversation_id, limit=limit)
        return data.get("items", []) if isinstance(data, dict) and isinstance(data.get("items"), list) else []

    def _attachment_path(self, account, asset_id):
        return f"/v1/accounts/{path_id(account)}/attachments/{path_id(asset_id)}/content"

    async def save_attachment(self, account, asset_id, max_bytes, root, channel_id, describe):
        async with self._media_response(self._attachment_path(account, asset_id), max_bytes) as response:
            return await media.save_response_media(response, max_bytes, root, channel_id, describe, identity=asset_id)

    async def download_attachment(self, account, asset_id, max_bytes):
        path = self._attachment_path(account, asset_id)
        data, mime, _ = await self._download(path, max_bytes)
        return data, mime

    async def image(self, account, message_id, quality, max_bytes):
        path = f"/v1/accounts/{path_id(account)}/messages/{path_id(message_id)}/image"
        return await self._download(path, max_bytes, params={"quality": quality})

    async def contact_requests(self, account, *, direction="incoming", actionable=True, limit=50, cursor=None, search=None):
        params = {"direction": direction, "search": search, "limit": limit, "cursor": cursor}
        if actionable is not None:
            params["actionable"] = "true" if actionable else "false"
        data = await self.get(f"/v1/accounts/{path_id(account)}/contact-requests", **params)
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise SourceError("invalid_response", "Hypo-WeChat 返回的好友申请列表无效")
        return data

    async def contact_request(self, account, request_id):
        data = await self.get(f"/v1/accounts/{path_id(account)}/contact-requests/{path_id(request_id)}")
        if not isinstance(data, dict) or not data.get("id"):
            raise SourceError("invalid_response", "Hypo-WeChat 返回的好友申请详情无效")
        return data

    async def operation_status(self, account, operation_id):
        return await _operation_status(self.http, account, operation_id)

    async def pages(self, path, limit=200, max_pages=250):
        cursor = None
        seen = set()
        for _ in range(max_pages):
            page = await self.get(path, limit=limit, cursor=cursor)
            if (not isinstance(page, dict) or not isinstance(page.get("items"), list)
                    or not all(isinstance(item, dict) for item in page["items"])):
                raise SourceError("invalid_response", "微信名录列表无效", reason="invalid_page")
            # Some snapshots retain a watermark on the last page. Only follow
            # nextCursor when hasMore is true or the older API omits it.
            next_cursor = None if page.get("hasMore") is False else page.get("nextCursor")
            if (page.get("hasMore") and not next_cursor) or (next_cursor and str(next_cursor) in seen):
                raise SourceError("invalid_response", "微信名录分页不完整", reason="invalid_page")
            yield page["items"]
            if not next_cursor:
                return
            seen.add(str(next_cursor))
            cursor = next_cursor
        raise SourceError("invalid_response", "微信名录分页超过上限", reason="page_limit")

    async def aclose(self):
        await self.http.aclose()


class HypoWechatSender(_MediaDownload):
    """使用独立发送令牌调用 Hypo-WeChat send-tasks，与只读源完全物理隔离。"""
    def __init__(self, url, token, timeout=10.0, transport=None):
        self.url = url.rstrip("/")
        self.transport = SendOnlyTransport(transport)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.http = httpx.AsyncClient(base_url=self.url, headers=headers, timeout=timeout,
                                      transport=self.transport, follow_redirects=False, trust_env=False)
        self.has_token = bool(token)

    async def social(self, account, method, resource, *, body=None, key=None, params=None):
        return await _request_json(self.http, method, f"/v1/accounts/{path_id(account)}/{resource}",
                                   headers={"Idempotency-Key": key} if key else {}, json=body, params=params)

    async def social_image(self, account, resource, max_bytes):
        return await self._download(f"/v1/accounts/{path_id(account)}/{resource}", max_bytes,
                                    metadata_header="x-qr-code-url")

    async def sticker_request(self, account, method, resource, *, key=None, revision=None, body=None, **params):
        headers = {}
        if key:
            headers["Idempotency-Key"] = key
        if revision is not None:
            headers["If-Match"] = '"' + str(revision).strip('"') + '"'
        return await _request_json(self.http, method, f"/v1/accounts/{path_id(account)}/{resource}",
            headers=headers, json=body, params={k: v for k, v in params.items() if v is not None})

    async def sticker_job(self, account, job_id):
        return await self.sticker_request(account, "GET", f"jobs/{path_id(job_id)}")

    async def sticker_saved_add(self, account, source, key):
        return await self.sticker_request(account, "POST", "stickers/saved", key=key, body={"source": source})

    async def sticker_saved_move(self, account, sticker_id, after_id, revision, key):
        return await self.sticker_request(account, "PATCH", f"stickers/saved/{path_id(sticker_id)}",
            key=key, revision=revision, body={"position": {"afterId": after_id}})

    async def sticker_saved_delete(self, account, sticker_id, revision, key):
        return await self.sticker_request(account, "DELETE", f"stickers/saved/{path_id(sticker_id)}",
                                          key=key, revision=revision)

    async def sticker_sync(self, account, key, scope="saved"):
        return await self.sticker_request(account, "POST", "stickers/sync", key=key, body={"scope": scope})

    async def sticker_download(self, account, key, body):
        return await self.sticker_request(account, "POST", "stickers/downloads", key=key, body=body)

    async def media_content(self, account, media_id, max_bytes):
        path = f"/v1/accounts/{path_id(account)}/media/{path_id(media_id)}/content"
        return await self._download(path, max_bytes)

    async def operation_status(self, account, operation_id):
        return await _operation_status(self.http, account, operation_id)

    async def typing(self, account, conversation, active, mode="typing"):
        return await _request_json(self.http, "PUT",
            f"/v1/accounts/{path_id(account)}/conversations/{path_id(conversation)}/typing",
            json={"active": active, "mode": mode})

    async def forward(self, account, body, key):
        return await _request_json(self.http, "POST", f"/v1/accounts/{path_id(account)}/forwards",
                                   headers={"Idempotency-Key": key}, json=body)

    async def recall(self, account, message_id, server_id, key):
        return await _request_json(self.http, "POST",
            f"/v1/accounts/{path_id(account)}/messages/{path_id(message_id)}/recall",
            headers={"Idempotency-Key": key}, json={"serverId": server_id})

    async def create_native_task(self, account, target, kind, fields, key):
        result = await _request_json(self.http, "POST", f"/v1/accounts/{path_id(account)}/send-tasks",
            headers={"Idempotency-Key": key}, json={"targetId": target, "kind": kind, **fields})
        task = result.get("task", result) if isinstance(result, dict) else None
        if not isinstance(task, dict) or not task.get("id"):
            raise SourceError("invalid_response", "Hypo-WeChat 未返回发送任务", 502)
        return task

    async def create_send_task(self, account: str, target_id: str, text: str, idempotency_key: str,
                               *, quote: dict | None = None, mentions: dict | None = None) -> dict:
        fields = {"text": text}
        if quote is not None:
            fields["quote"] = quote
        if mentions is not None:
            fields["mentions"] = mentions
        return await self.create_native_task(account, target_id, "text", fields, idempotency_key)

    async def create_file_send_task(self, account, target_id, *, kind, path, filename, media_type,
                                    idempotency_key, image_quality=None, **options):
        fields = {"path": path, "filename": filename, "mediaType": media_type}
        if kind == "image" and image_quality:
            fields["imageQuality"] = image_quality
        fields.update({to_camel(k): v for k, v in options.items()})
        return await self.create_native_task(account, target_id, kind, fields, idempotency_key)

    async def create_sticker_send_task(self, account: str, target_id: str, *,
                                       idempotency_key: str, source: dict) -> dict:
        result = await _request_json(
            self.http,
            "POST",
            f"/v1/accounts/{account}/send-tasks",
            headers={"Idempotency-Key": idempotency_key},
            json={"targetId": target_id, "kind": "sticker", **source},
        )
        task = result.get("task", result) if isinstance(result, dict) else None
        if not isinstance(task, dict) or not task.get("id"):
            raise SourceError("invalid_response", "Hypo-WeChat 未返回表情发送任务", 502)
        return task

    async def get_send_task(self, task_id: str, *, wait_ms: int | None = None) -> dict:
        # 为返回回执预留一秒。读超时过短时退回普通查询，由调用方退避。
        read_timeout = self.http.timeout.read
        if wait_ms is not None and read_timeout is not None:
            wait_ms = min(wait_ms, max(0, int((read_timeout - 1) * 1000)))
        params = {"wait_ms": wait_ms} if wait_ms is not None and wait_ms > 0 else None
        return await _request_json(self.http, "GET", f"/v1/send-tasks/{task_id}", params=params)

    async def accept_contact_request(self, account: str, request_id: str, *, expected_version: str,
                                     idempotency_key: str, privacy=None) -> dict:
        if not isinstance(expected_version, str) or not expected_version.strip():
            raise SourceError("invalid_request", "通过好友申请必须提供 expectedVersion", 400)
        result = await _request_json(
            self.http,
            "POST",
            f"/v1/accounts/{path_id(account)}/contact-requests/{path_id(request_id)}/accept",
            headers={"Idempotency-Key": idempotency_key},
            json={"expectedVersion": expected_version, **({"privacy": privacy} if privacy is not None else {})},
        )
        if not isinstance(result, dict) or not (result.get("operationId") or result.get("id")):
            raise SourceError("invalid_response", "Hypo-WeChat 未返回好友申请操作", 502)
        return result

    async def aclose(self):
        await self.http.aclose()
