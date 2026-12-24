"""Hypo-QQ 采集和助手发送使用相互隔离的传输层。"""
import json
import logging
import re
from urllib.parse import quote
import httpx
from adapters.kit.media import DownloadTooLarge, bounded_content, save_response_media
from hypo_agent.schema import AgentError
from .config import validate_loopback_url

log = logging.getLogger("adapters.qq")

# 在 Hypo-QQ 上有写效果或属于发送路径的接口。
FORBIDDEN_PATHS = re.compile(r"/(send-tasks|consumers|webhooks|resolve-target)(/|$)")
SECRET_QUERY = re.compile(r"(?i)\b(token|access_token|api_key|key|secret|password|auth)=([^&\s]+)")


def redact(text) -> str:
    """去掉 URL 查询串和文本里形如 token=… 的值，以及 Bearer 令牌。"""
    text = SECRET_QUERY.sub(lambda m: m[0] if m[2] == "[REDACTED]" else m[1] + "=***", str(text))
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
        self.inner = inner or httpx.AsyncHTTPTransport(trust_env=False)
        self.blocked = 0

    async def handle_async_request(self, request):
        try:
            validate_loopback_url(request.url)
        except ValueError as exc:
            self.blocked += 1
            raise AgentError("forbidden", str(exc)) from None
        path = request.url.path
        resolve = request.method == "POST" and re.fullmatch(r"/v1/accounts/[^/]+/resolve-target", path)
        if not resolve and (request.method != "GET" or FORBIDDEN_PATHS.search(path)):
            self.blocked += 1
            raise AgentError("forbidden", "QQ 适配器只读，拒绝向 Hypo-QQ 发出写请求")
        return await self.inner.handle_async_request(request)

    async def aclose(self):
        await self.inner.aclose()


class SourceError(Exception):
    def __init__(self, code, message, status=None, details=None):
        self.code, self.status, self.details = code, status, details or {}
        super().__init__(message)


def path_id(value):
    if not isinstance(value, str) or not value or value in {".", ".."} or "/" in value or "\\" in value:
        raise SourceError("invalid_id", "Hypo-QQ 标识无效")
    return quote(value, safe="")


class HypoQQSource:
    def __init__(self, url, token, timeout=10.0, transport=None):
        validate_loopback_url(url)
        self.url = url.rstrip("/")
        self.transport = ReadOnlyTransport(transport)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.http = httpx.AsyncClient(base_url=self.url, headers=headers, timeout=timeout,
                                      transport=self.transport, follow_redirects=False, trust_env=False)
        read_timeout = self.http.timeout.read
        self.attachment_timeout = httpx.Timeout(self.http.timeout)
        if read_timeout is not None:
            self.attachment_timeout.read = max(20.0, read_timeout)
        self.query_timeout = httpx.Timeout(self.http.timeout)
        if read_timeout is not None:
            self.query_timeout.read = max(15.0, read_timeout)
        self.has_token = bool(token)

    async def get(self, path, **params):
        return await self._read("GET", path, params=params)

    async def query(self, account, resource, **params):
        path = f"/v1/accounts/{path_id(account)}/{resource}"
        if resource == "resolve-target":
            return await self._read("POST", path, json={"name": params["name"]}, timeout=self.query_timeout)
        return await self._read("GET", path, params=params, timeout=self.query_timeout)

    async def _read(self, method, path, *, params=None, **options):
        params = {k: v for k, v in (params or {}).items() if v is not None}
        try:
            response = await self.http.request(method, path, params=params, **options)
        except httpx.HTTPError as exc:
            raise SourceError("unreachable", f"Hypo-QQ 不可达：{type(exc).__name__}") from None
        if response.status_code >= 400:
            try:
                body = response.json()
            except ValueError:
                body = {}
            body = body if isinstance(body, dict) else {}
            raise SourceError(body.get("code") or "http_error", body.get("message") or "请求失败",
                              response.status_code, body.get("details"))
        try:
            return response.json()
        except ValueError:
            # 200 但不是 JSON（代理错误页之类）：按读取失败处理，不让异常冒到循环外。
            raise SourceError("invalid_response", "Hypo-QQ 返回的不是 JSON", response.status_code) from None

    async def health(self):
        return await self.get("/v1/health")

    async def events(self, after, limit):
        return await self.get("/v1/events", after=str(after), limit=limit)

    async def list_attachments(self, account, message_id):
        data = await self.get(f"/v1/accounts/{path_id(account)}/messages/{path_id(message_id)}/attachments")
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise SourceError("invalid_response", "Hypo-QQ 返回的附件列表无效")
        return data["items"]

    async def download_attachment(self, account, asset_id, max_bytes, *, root, channel_id, describe):
        path = f"/v1/accounts/{path_id(account)}/attachments/{path_id(asset_id)}/content"
        try:
            async with self.http.stream("GET", path, headers={"Accept-Encoding": "identity"},
                                        timeout=self.attachment_timeout) as response:
                if response.status_code == 409:
                    code = "attachment_pending"
                    try:
                        body = json.loads(await bounded_content(response, 8192))
                        if isinstance(body, dict) and body.get("code") == "attachment_unavailable":
                            code = "attachment_unavailable"
                    except ValueError:
                        pass
                    raise SourceError(code, "Hypo-QQ 附件暂不可读取", response.status_code)
                if response.status_code != 200:
                    raise SourceError("http_error", "Hypo-QQ 附件下载失败", response.status_code)
                return await save_response_media(response, max_bytes, root, channel_id, describe)
        except DownloadTooLarge:
            raise SourceError("oversized", "附件超过下载大小上限") from None
        except ValueError:
            raise SourceError("invalid_response", "Hypo-QQ 附件下载响应无效") from None
        except httpx.HTTPError as exc:
            raise SourceError("unreachable", f"Hypo-QQ 附件下载失败：{type(exc).__name__}") from None

    async def pages(self, path, limit=200, max_pages=50):
        cursor = None
        seen = set()
        for _ in range(max_pages):
            page = await self.get(path, limit=limit, cursor=cursor)
            yield page.get("items", [])
            cursor = page.get("nextCursor")
            if not cursor or str(cursor) in seen:
                return
            seen.add(str(cursor))

    async def aclose(self):
        await self.http.aclose()


class SendOnlyTransport(httpx.AsyncBaseTransport):
    """发送凭据只能访问同一回环服务和绑定账号的写接口。"""
    def __init__(self, url, account, inner=None):
        validate_loopback_url(url)
        self.origin = httpx.URL(url)
        self.prefix = f"/v1/accounts/{account}/"
        self.inner = inner or httpx.AsyncHTTPTransport(trust_env=False)

    async def handle_async_request(self, request):
        url = request.url
        path = url.path
        allowed = False
        if (url.scheme, url.host, url.port) == (self.origin.scheme, self.origin.host, self.origin.port):
            if request.method == "GET":
                allowed = re.fullmatch(r"/v1/send-tasks/[^/]+", path)
            elif request.method == "POST" and path.startswith(self.prefix):
                resource = path[len(self.prefix):]
                allowed = (resource == "send-tasks" and request.headers.get("Idempotency-Key")
                           or re.fullmatch(r"messages/[^/]+/recall|groups/[0-9]+/messages/[0-9]+/reaction", resource))
        if not allowed:
            raise AgentError("forbidden", "QQ 发送端只允许已绑定助手账号的发送、查询、撤回和表态")
        return await self.inner.handle_async_request(request)

    async def aclose(self):
        await self.inner.aclose()


class HypoQQSendClient:
    def __init__(self, url, channel, binding, timeout=10.0, transport=None, *, read_token=None):
        from pathlib import Path

        if (channel.seen_from != "assistant" or not channel.enabled or channel.id != binding.channel_id
                or not binding.allow_send or binding.account == "qq-local" or channel.id == "qq_owner"):
            raise ValueError("只允许已授权的助手渠道创建发送端")
        self.prefix = f"/v1/accounts/{path_id(binding.account)}"
        token = Path(binding.send_token_file).expanduser().read_text().strip()
        if not token or token == read_token:
            raise ValueError("QQ 发送令牌不能为空或与采集令牌相同")
        self.http = httpx.AsyncClient(base_url=url, timeout=timeout, trust_env=False, follow_redirects=False,
            headers={"Authorization": f"Bearer {token}"}, transport=SendOnlyTransport(url, binding.account, transport))

    async def create(self, payload, key):
        timeout = httpx.Timeout(self.http.timeout)
        if payload.get("path") and timeout.read is not None:
            # Hypo-QQ 在返回任务前同步拷贝文件并计算摘要。
            timeout.read = max(timeout.read, 60.0)
        return await self.http.post(f"{self.prefix}/send-tasks", json=payload,
                                    headers={"Idempotency-Key": key}, timeout=timeout)

    async def task(self, task_id):
        return await self.http.get(f"/v1/send-tasks/{path_id(task_id)}")

    async def recall(self, message_id):
        return await self.http.post(f"{self.prefix}/messages/{path_id(message_id)}/recall")

    async def reaction(self, group_id, message_seq, payload):
        return await self.http.post(
            f"{self.prefix}/groups/{path_id(str(group_id))}/messages/{path_id(str(message_seq))}/reaction",
            json=payload)

    async def aclose(self):
        await self.http.aclose()
