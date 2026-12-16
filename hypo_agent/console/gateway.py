"""Authenticate browser sessions before serving the public console or proxying Core."""
import argparse
import asyncio
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import stat
import subprocess
import threading
import time
from collections import Counter, deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing
from html import escape
from pathlib import Path
from string import Template
from urllib.parse import parse_qs, quote, unquote

import anyio
import httpx
import yaml
from fastapi import FastAPI, Request
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.requests import ClientDisconnect
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse

from hypo_agent.brand import APP_NAME

CORE_PREFIX = "/api/core"
STREAM_PATH = "/api/core/v1/console/stream"
# Keep these method and path patterns in sync with console_web/vite.config.ts.
ID = r"[A-Za-z0-9_-]+"
REPORT_PATH = r"[0-9]{4}/[0-9]{2}/[0-9]{2}/[A-Za-z0-9][A-Za-z0-9._-]{0,119}\.md"
CORE_ALLOW = {
    "GET": re.compile(
        rf"/api/core/v1/console/(traces|traces/{ID}|stream|overview|facets|asks|digest|"
        rf"followups|knowledge|architecture|reports|reports/{REPORT_PATH})"
    ),
    "POST": re.compile(rf"/api/core/v1/console/(say|asks/{ID}/answer|knowledge/{ID}/(confirm|reject))"),
}
HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "proxy-connection", "te", "trailer", "transfer-encoding", "upgrade",
}
SECURITY_HEADERS = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "same-origin",
}
STREAM_HEADERS = {"cache-control": "no-cache", "x-accel-buffering": "no"}
CORE_TIMEOUT = httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0)
MAX_BODY = 2 * 1024 * 1024
SESSION_TTL = 8 * 3600
PERSISTENT_TTL = 30 * 24 * 3600
LOGIN_WINDOW = 300
LOGIN_LIMIT = 10
AUTH_WORKERS = 2
SSE_RECHECK_INTERVAL = 2.0

LOGIN_PAGE = Template("""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>$app_name 控制台</title>
  <style>
    :root { color-scheme: light; font-family: system-ui, "PingFang SC", sans-serif;
      color: #182621; background: #eef3ef; }
    * { box-sizing: border-box; }
    body { margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 1rem; }
    main { width: min(100%, 26rem); padding: clamp(1.25rem, 6vw, 2.5rem); background: #fff;
      border: 1px solid #d9e4dc; border-radius: 1.2rem; box-shadow: 0 1rem 3rem #18262112; }
    h1 { margin: 0 0 1.75rem; font-size: clamp(1.4rem, 5vw, 1.75rem); }
    form { display: grid; gap: .65rem; }
    label { font-size: .95rem; }
    input, button { font: inherit; }
    input:not([type=checkbox]) { width: 100%; min-width: 0; padding: .65rem .75rem;
      border: 1px solid #aebfb4; border-radius: .5rem; background: #fbfdfb; }
    .password { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: .5rem; }
    button { border: 0; border-radius: .5rem; cursor: pointer; min-height: 2.75rem; }
    #toggle { background: #eaf2ec; color: #19432f; min-width: 3.5rem; padding: 0 .6rem; }
    .remember { display: flex; align-items: center; gap: .45rem; margin: .45rem 0; }
    input[type=checkbox] { accent-color: #235940; }
    button[type=submit] { background: #235940; color: #fff; font-weight: 600; }
    :focus-visible { outline: 2px solid #277c58; outline-offset: 2px; }
    [role=alert] { color: #9c2222; margin: 0 0 1rem; }
  </style>
</head>
<body>
  <main>
    <h1>$app_name 控制台</h1>
    $error
    <form method="post" action="/login">
      <input type="hidden" name="csrf" value="$csrf">
      <input type="hidden" name="next" value="$next">
      <label for="username">用户名</label>
      <input id="username" name="username" autocomplete="username" value="$username" required>
      <label for="password">密码</label>
      <div class="password">
        <input id="password" name="password" type="password" autocomplete="current-password" required>
        <button id="toggle" type="button" aria-controls="password" aria-label="显示密码">显示</button>
      </div>
      <label class="remember"><input type="checkbox" name="remember" value="1" checked> 保持登录 30 天</label>
      <button type="submit">登录</button>
    </form>
  </main>
  <script>
    const password = document.getElementById("password");
    const toggle = document.getElementById("toggle");
    toggle.addEventListener("click", () => {
      const show = password.type === "password";
      password.type = show ? "text" : "password";
      toggle.textContent = show ? "隐藏" : "显示";
      toggle.setAttribute("aria-label", show ? "隐藏密码" : "显示密码");
    });
  </script>
</body>
</html>
""")


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _verify_bcrypt(password: str, hashed: bytes) -> bool:
    try:
        import bcrypt
    except ModuleNotFoundError:
        helper = (
            "import bcrypt,json,sys\n"
            "password,hashed=json.load(sys.stdin)\n"
            "sys.exit(0 if bcrypt.checkpw(password.encode('utf-8'),hashed.encode('ascii')) else 1)\n"
        )
        try:
            result = subprocess.run(
                ["/usr/bin/python3", "-I", "-c", helper],
                input=json.dumps([password, hashed.decode("ascii")]), text=True, env={},
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            )
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0

    try:
        return bcrypt.checkpw(password.encode("utf-8"), hashed)
    except ValueError:
        return False


class _Sessions:
    def __init__(self, path: Path):
        self.path = path
        self.read_uri = path.resolve().as_uri() + "?mode=ro"
        self.reader = None
        self.reader_lock = threading.Lock()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._check_mode(path.parent, stat.S_IFDIR, 0o700)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        self._check_mode(path, stat.S_IFREG, 0o600)
        with closing(sqlite3.connect(path, timeout=5.0)) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY,
                    csrf_token TEXT NOT NULL,
                    password_fingerprint TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    persistent INTEGER NOT NULL
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS sessions_expires ON sessions(expires_at)")

    @staticmethod
    def _check_mode(path: Path, kind: int, permissions: int) -> None:
        mode = path.lstat().st_mode
        if stat.S_IFMT(mode) != kind or stat.S_IMODE(mode) != permissions:
            raise ValueError(f"session storage requires mode {permissions:04o}: {path}")

    def create(self, fingerprint: str, persistent: bool) -> str:
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        expires = now + (PERSISTENT_TTL if persistent else SESSION_TTL)
        with closing(sqlite3.connect(self.path, timeout=5.0)) as db, db:
            db.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            db.execute(
                "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?)",
                (_sha256(token.encode()), secrets.token_urlsafe(32), fingerprint, now, expires, int(persistent)),
            )
        return token

    def valid(self, token: str, fingerprint: str | None) -> bool:
        if fingerprint is None:
            return False
        with self.reader_lock:
            if self.reader is None:
                self.reader = sqlite3.connect(self.read_uri, uri=True, timeout=5.0, check_same_thread=False)
            with closing(self.reader.execute(
                "SELECT 1 FROM sessions WHERE token_hash = ? AND password_fingerprint = ? AND expires_at > ?",
                (_sha256(token.encode()), fingerprint, int(time.time())),
            )) as cursor:
                return cursor.fetchone() is not None

    def close(self) -> None:
        with self.reader_lock:
            if self.reader is not None:
                self.reader.close()
                self.reader = None

    def revoke(self, token: str) -> None:
        with closing(sqlite3.connect(self.path, timeout=5.0)) as db, db:
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (_sha256(token.encode()),))


class _LoginLimits:
    """Reserve slots while asynchronous password checks are in flight."""

    def __init__(self):
        self.failures: dict[str, deque[float]] = {}
        self.pending: Counter[str] = Counter()
        self.cleanup_at = 0.0

    def _prune(self, ip: str, now: float) -> int:
        failures = self.failures.get(ip)
        if failures:
            while failures and failures[0] <= now - LOGIN_WINDOW:
                failures.popleft()
            if not failures:
                del self.failures[ip]
        return len(failures) if failures else 0

    def reserve(self, ip: str) -> bool:
        now = time.monotonic()
        if now >= self.cleanup_at:
            for key in list(self.failures):
                self._prune(key, now)
            self.cleanup_at = now + LOGIN_WINDOW
        if self._prune(ip, now) + self.pending[ip] >= LOGIN_LIMIT:
            return False
        self.pending[ip] += 1
        return True

    def finish(self, ip: str, failed: bool) -> None:
        self.pending[ip] -= 1
        if not self.pending[ip]:
            del self.pending[ip]
        if failed:
            self.failures.setdefault(ip, deque()).append(time.monotonic())


def _client_ip(request: Request) -> str:
    peer = request.client.host if request.client else ""
    forwarded = request.headers.get("x-real-ip")
    if peer in {"127.0.0.1", "::1"} and forwarded:
        try:
            return str(ipaddress.ip_address(forwarded))
        except ValueError:
            pass
    return peer


def _safe_next(target: str) -> str:
    decoded = unquote(target)
    if (
        not target.startswith("/") or decoded.startswith("//")
        or "\\" in decoded or any(ord(char) < 32 or ord(char) == 127 for char in decoded)
    ):
        return "/"
    return target


def _is_api(path: str) -> bool:
    return path == "/api" or path.startswith("/api/")


class _SecurityHeaders:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.update(SECURITY_HEADERS)
                path = scope["path"]
                event_stream = headers.get("x-accel-buffering") == "no" and (
                    path == STREAM_PATH or headers.get("content-type", "").startswith("text/event-stream")
                )
                if path in {"/login", "/logout"} or (_is_api(path) and not event_stream):
                    headers["cache-control"] = "no-store"
            await send(message)

        await self.app(scope, receive, send_with_headers)


def _not_found() -> JSONResponse:
    return JSONResponse({"code": "not_found", "message": "没有这个接口", "retryable": False}, 404)


def _unauthorized() -> JSONResponse:
    return JSONResponse({"code": "unauthorized", "message": "登录已失效，请重新登录", "login": "/login"}, 401)


def _forbidden() -> JSONResponse:
    return JSONResponse({"code": "forbidden", "message": "请求校验失败，请刷新页面后重试"}, 403)


class _BodyTooLarge(Exception):
    pass


async def _read_body(request: Request, limit: int) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise _BodyTooLarge
        body.extend(chunk)
    return bytes(body)


def _forward_headers(headers, excluded: set[str]) -> dict[str, str]:
    connection = {value.strip().lower() for value in headers.get("connection", "").split(",")}
    denied = HOP_HEADERS | connection | excluded
    return {key: value for key, value in headers.items() if key.lower() not in denied}


class _CoreStream(StreamingResponse):
    def __init__(
        self,
        upstream: httpx.Response,
        headers: dict[str, str],
        session_check: Callable[[], bool] | None = None,
        recheck_interval: float = SSE_RECHECK_INTERVAL,
    ):
        self.upstream = upstream
        self.session_check = session_check
        self.recheck_interval = recheck_interval
        super().__init__(self._chunks(), status_code=upstream.status_code, headers=headers)

    async def _session_ok(self) -> bool:
        if self.session_check is None:
            return True
        return await run_in_threadpool(self.session_check)

    async def _chunks(self):
        try:
            if self.upstream.is_stream_consumed:
                if not await self._session_ok():
                    return
                # Mock transports can supply an already buffered response.
                yield self.upstream.content
            else:
                async for chunk in self.upstream.aiter_bytes():
                    if not await self._session_ok():
                        return
                    yield chunk
        except httpx.RequestError:
            # Headers are already sent. Ending the stream lets EventSource reconnect.
            return

    async def __call__(self, scope, receive, send):
        started = False
        completed = False
        revoked = False

        async def tracked_send(message):
            nonlocal started, completed
            if message["type"] == "http.response.start":
                started = True
            elif message["type"] == "http.response.body" and not message.get("more_body", False):
                completed = True
            await send(message)

        try:
            # Watch for disconnects and session revocation even while the upstream is idle.
            async with anyio.create_task_group() as group:
                async def stream():
                    try:
                        await self.stream_response(tracked_send)
                    except OSError:
                        pass
                    finally:
                        group.cancel_scope.cancel()

                async def watch_session():
                    nonlocal revoked
                    if self.session_check is None:
                        return
                    while True:
                        await anyio.sleep(self.recheck_interval)
                        if not await self._session_ok():
                            revoked = True
                            group.cancel_scope.cancel()
                            return

                group.start_soon(stream)
                if self.session_check is not None:
                    group.start_soon(watch_session)
                await self.listen_for_disconnect(receive)
                group.cancel_scope.cancel()
        finally:
            with anyio.CancelScope(shield=True):
                await self.upstream.aclose()
                if revoked and started and not completed:
                    try:
                        await send({"type": "http.response.body", "body": b"", "more_body": False})
                    except OSError:
                        pass


def _is_same_origin(request: Request, public_origin: str) -> bool:
    origin = request.headers.get("origin")
    if origin is not None:
        return origin == public_origin
    return request.headers.get("sec-fetch-site", "").lower() == "same-origin"


async def _proxy(
    request: Request,
    client: httpx.AsyncClient,
    core_url: str,
    console_token: str,
    *,
    session_check: Callable[[], bool] | None = None,
    sse_recheck_interval: float = SSE_RECHECK_INTERVAL,
) -> Response:
    try:
        body = await _read_body(request, MAX_BODY)
    except _BodyTooLarge:
        return JSONResponse({"code": "payload_too_large", "message": "请求内容过大"}, 413)
    except ClientDisconnect:
        return Response(status_code=400)

    path = request.scope["path"]
    target = httpx.URL(core_url.rstrip("/") + path[len(CORE_PREFIX):]).copy_with(
        query=request.scope["query_string"]
    )
    headers = _forward_headers(request.headers, {"authorization", "cookie", "host", "content-length"})
    headers["authorization"] = f"Bearer {console_token}"
    upstream_request = httpx.Request(
        request.method, target, headers=headers, content=body,
        extensions={"timeout": CORE_TIMEOUT.as_dict()},
    )
    upstream = None
    streaming = False
    try:
        with anyio.fail_after(10.0):
            upstream = await client.send(upstream_request, stream=True, auth=None, follow_redirects=False)
        headers = _forward_headers(upstream.headers, {
            "set-cookie", "content-encoding", "content-length", "x-accel-buffering",
        })
        if path == STREAM_PATH or upstream.headers.get("content-type", "").startswith("text/event-stream"):
            response = _CoreStream(
                upstream,
                headers | STREAM_HEADERS,
                session_check=session_check,
                recheck_interval=sse_recheck_interval,
            )
            streaming = True
            return response
        with anyio.fail_after(10.0):
            content = await upstream.aread()
        return Response(content, status_code=upstream.status_code, headers=headers)
    except (httpx.RequestError, TimeoutError):
        return JSONResponse({"code": "unavailable", "message": "连不上核心服务", "retryable": True}, 502)
    finally:
        if upstream is not None and not streaming:
            with anyio.CancelScope(shield=True):
                await upstream.aclose()


def _serve_file(dist_dir: Path, path: str, *, spa_fallback: bool = True) -> Response:
    if ".." in path.split("/") or "\\" in path or "\x00" in path:
        return _not_found()
    try:
        target = (dist_dir / path.lstrip("/")).resolve()
        index = (dist_dir / "index.html").resolve()
    except (OSError, RuntimeError):
        return _not_found()
    if not target.is_relative_to(dist_dir):
        return _not_found()
    if not target.is_file():
        if (not spa_fallback or Path(path).suffix or path.startswith("/assets/")
                or not index.is_relative_to(dist_dir) or not index.is_file()):
            return _not_found()
        target = index
    cache = "no-cache"
    if path.startswith("/assets/") and target != index:
        cache = "private, max-age=31536000, immutable"
    return FileResponse(target, headers={"cache-control": cache, "vary": "Cookie"})


def create_app(
    dist_dir: Path,
    core_url: str,
    console_token: str,
    password_bcrypt_file: Path,
    session_db: Path,
    username: str = "admin",
    public_origin: str = "http://127.0.0.1:18433",
    verify_password: Callable[[str, bytes], bool] | None = None,
    http_client: httpx.AsyncClient | None = None,
    auth_workers: int = AUTH_WORKERS,
    sse_recheck_interval: float = SSE_RECHECK_INTERVAL,
) -> FastAPI:
    dist_dir = dist_dir.resolve()
    sessions = _Sessions(session_db)
    limits = _LoginLimits()
    secure = public_origin.startswith("https://")
    cookie_prefix = "__Host-" if secure else ""
    session_cookie = cookie_prefix + "hypo-agent-console"
    csrf_cookie = cookie_prefix + "hypo-agent-csrf"
    cookie_options = {"path": "/", "secure": secure, "httponly": True}
    verify = verify_password if verify_password is not None else _verify_bcrypt
    auth_slots = threading.BoundedSemaphore(max(1, auth_workers))
    auth_pool = ThreadPoolExecutor(max_workers=max(1, auth_workers), thread_name_prefix="gateway-auth")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            if http_client is not None:
                yield
            else:
                async with httpx.AsyncClient(trust_env=False) as client:
                    app.state.core_client = client
                    yield
        finally:
            auth_pool.shutdown(wait=False, cancel_futures=True)
            await run_in_threadpool(sessions.close)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(_SecurityHeaders)

    @app.exception_handler(500)
    async def server_error(request: Request, _error: Exception):
        headers = dict(SECURITY_HEADERS)
        if request.url.path in {"/login", "/logout"} or _is_api(request.url.path):
            headers["cache-control"] = "no-store"
        return JSONResponse({"code": "internal_error", "message": "控制台暂时无法处理请求"}, 500, headers=headers)

    hash_lock = threading.Lock()
    cached_hash = None

    def read_hash() -> bytes:
        nonlocal cached_hash
        with hash_lock:
            try:
                info = password_bcrypt_file.stat()
                key = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
                if cached_hash is None or cached_hash[0] != key:
                    with password_bcrypt_file.open("rb") as file:
                        info = os.fstat(file.fileno())
                        key = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
                        cached_hash = key, file.read().strip()
                return cached_hash[1]
            except OSError:
                cached_hash = None
                return b""

    def fingerprint(hashed: bytes) -> str:
        return _sha256(username.encode() + hashed)

    def token_valid(token: str | None) -> bool:
        if not token:
            return False
        hashed = read_hash()
        return sessions.valid(token, fingerprint(hashed) if hashed else None)

    def authenticated(request: Request) -> bool:
        return token_valid(request.cookies.get(session_cookie))

    def login_page(target: str, error: str = "", status: int = 200) -> HTMLResponse:
        nonce = secrets.token_urlsafe(32)
        content = LOGIN_PAGE.substitute(
            app_name=escape(APP_NAME),
            csrf=nonce, next=escape(target), username=escape(username),
            error=f'<p role="alert">{escape(error)}</p>' if error else "",
        )
        response = HTMLResponse(content, status_code=status)
        response.set_cookie(csrf_cookie, nonce, samesite="strict", **cookie_options)
        return response

    @app.get("/_health")
    async def health():
        return {"ok": True}

    @app.get("/login")
    def get_login(request: Request):
        target = _safe_next(request.query_params.get("next", "/"))
        return RedirectResponse(target, 303) if authenticated(request) else login_page(target)

    @app.post("/login")
    async def post_login(request: Request):
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != (
            "application/x-www-form-urlencoded"
        ):
            return _forbidden()
        try:
            data = await _read_body(request, 16 * 1024)
            form = parse_qs(data.decode(), keep_blank_values=True, max_num_fields=16, errors="strict")
        except (ValueError, _BodyTooLarge, ClientDisconnect):
            return _forbidden()

        csrf = request.cookies.get(csrf_cookie)
        if not csrf or not hmac.compare_digest(csrf.encode(), form.get("csrf", [""])[0].encode()):
            return _forbidden()
        target = _safe_next(form.get("next", ["/"])[0])
        ip = _client_ip(request)
        if not auth_slots.acquire(blocking=False):
            return login_page(target, "当前登录请求较多，请稍后重试", 429)
        if not limits.reserve(ip):
            auth_slots.release()
            return login_page(target, "登录失败次数过多，请稍后重试", 429)

        def check_credentials() -> bytes:
            candidate = form.get("username", [""])[0].encode()
            hashed = read_hash()
            if hashed and hmac.compare_digest(candidate, username.encode()):
                if verify(form.get("password", [""])[0], hashed):
                    return hashed
            return b""

        hashed = b""
        try:
            loop = asyncio.get_running_loop()
            hashed = await loop.run_in_executor(auth_pool, check_credentials)
        finally:
            auth_slots.release()
            limits.finish(ip, failed=not hashed)
        if not hashed:
            return login_page(target, "用户名或密码错误", 401)

        persistent = "remember" in form
        token = await run_in_threadpool(sessions.create, fingerprint(hashed), persistent)
        response = RedirectResponse(target, 303)
        response.set_cookie(
            session_cookie, token, max_age=PERSISTENT_TTL if persistent else None,
            samesite="lax", **cookie_options,
        )
        response.delete_cookie(csrf_cookie, samesite="strict", **cookie_options)
        return response

    @app.post("/logout")
    def logout(request: Request):
        if not authenticated(request):
            return _unauthorized()
        if not _is_same_origin(request, public_origin):
            return _forbidden()
        sessions.revoke(request.cookies[session_cookie])
        response = RedirectResponse("/login", 303)
        response.delete_cookie(session_cookie, samesite="lax", **cookie_options)
        return response

    async def dispatch(request: Request) -> Response:
        path = request.scope["path"]
        if _is_api(path):
            token = request.cookies.get(session_cookie)
            if not await run_in_threadpool(token_valid, token):
                return _unauthorized()
            if path == "/api/sim-channels" and request.method == "GET":
                return JSONResponse({"channels": []})
            pattern = CORE_ALLOW.get(request.method)
            raw_path = request.scope.get("raw_path")
            original = unquote(raw_path.decode("ascii", errors="replace")) if raw_path else path
            if (
                not pattern or not pattern.fullmatch(path)
                or ".." in path or ".." in original or "//" in original
            ):
                return _not_found()
            if request.method in {"POST", "DELETE"} and not _is_same_origin(request, public_origin):
                return _forbidden()
            client = http_client if http_client is not None else app.state.core_client
            return await _proxy(
                request,
                client,
                core_url,
                console_token,
                session_check=lambda: token_valid(token),
                sse_recheck_interval=sse_recheck_interval,
            )

        if request.method not in {"GET", "HEAD"}:
            return _not_found()
        if not await run_in_threadpool(authenticated, request):
            if path == "/assets" or path.startswith("/assets/") or Path(path).suffix:
                return _unauthorized()
            raw_path = request.scope.get("raw_path") or quote(path).encode()
            query = request.scope["query_string"]
            target = raw_path + (b"?" + query if query else b"")
            return RedirectResponse("/login?next=" + quote(target, safe=""), 303)
        return await run_in_threadpool(_serve_file, dist_dir, path)

    async def fallback(scope, receive, send):
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        response = await dispatch(Request(scope, receive))
        await response(scope, receive, send)

    app.mount("/", fallback)
    return app


def main() -> None:
    import uvicorn

    repo = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=f"{APP_NAME} 控制台网关")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18433)
    parser.add_argument("--config-dir", type=Path, default=os.environ.get("HYPO_CONFIG_DIR", repo / "config"))
    parser.add_argument("--dist-dir", type=Path, default=repo / "console_web" / "dist")
    parser.add_argument("--password-bcrypt-file", type=Path,
                        default=Path("~/.config/hypo-agent/console-password.bcrypt"))
    parser.add_argument("--session-db", type=Path,
                        default=Path("~/.local/state/hypo-agent-console-gateway/sessions.sqlite3"))
    parser.add_argument("--username", default="admin")
    parser.add_argument("--public-origin", default="http://127.0.0.1:18433")
    args = parser.parse_args()

    core_url = os.environ.get("HYPO_CORE_URL")
    console_token = os.environ.get("HYPO_CONSOLE_TOKEN")
    runtime = {}
    if core_url is None or console_token is None:
        try:
            runtime = yaml.safe_load((args.config_dir.expanduser() / "runtime.yaml").read_text(encoding="utf-8")) or {}
        except FileNotFoundError:
            pass
        except (OSError, UnicodeError, yaml.YAMLError):
            parser.error("无法读取 runtime.yaml")
        if not isinstance(runtime, dict):
            parser.error("runtime.yaml 必须包含配置映射")
    if core_url is None:
        host = runtime.get("host", "127.0.0.1")
        host = "[::1]" if host == "::1" else host
        core_url = f"http://{host}:{runtime.get('port', 18430)}"
    if console_token is None:
        console_token = runtime.get("console_token")
    if not isinstance(console_token, str) or not console_token.strip():
        parser.error("请通过 HYPO_CONSOLE_TOKEN 或 runtime.yaml 配置 console_token")

    app = create_app(
        args.dist_dir.expanduser(), core_url, console_token, args.password_bcrypt_file.expanduser(),
        args.session_db.expanduser(), username=args.username, public_origin=args.public_origin,
    )
    # Use the socket peer for rate-limit trust decisions, before any forwarded headers.
    uvicorn.run(app, host=args.host, port=args.port, proxy_headers=False, workers=1)


if __name__ == "__main__":
    main()
