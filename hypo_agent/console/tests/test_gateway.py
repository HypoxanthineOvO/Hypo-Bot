import asyncio
import builtins
import hashlib
import json
import re
import secrets
import sqlite3
import stat
import subprocess
from contextlib import asynccontextmanager, closing
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from hypo_agent.console import gateway

ORIGIN = "https://agent.example.test"
BASE = "/api/core/v1/console"
CSRF_COOKIE = "__Host-hypo-agent-csrf"
SESSION_COOKIE = "__Host-hypo-agent-console"
FIXTURE_HASH = b"fixture-bcrypt"
FIXTURE_PASSWORD = "fixture-password"
CORE_TOKEN = "fixture-core-token"


@pytest.fixture
def gateway_app(tmp_path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<main>console</main>")
    (dist / "assets" / "console.js").write_text("console.log('ready')")
    outside = tmp_path / "private.txt"
    outside.write_text("outside dist")
    (dist / "assets" / "outside.txt").symlink_to(outside)
    password_file = tmp_path / "password.bcrypt"
    password_file.write_bytes(FIXTURE_HASH + b"\n")
    session_db = tmp_path / "state" / "sessions.sqlite3"

    @asynccontextmanager
    async def make(*, handler=None, peer="127.0.0.1", origin=ORIGIN, real_bcrypt=False,
                   verify_password=None, auth_workers=gateway.AUTH_WORKERS,
                   sse_recheck_interval=gateway.SSE_RECHECK_INTERVAL):
        calls = []

        def upstream(request):
            calls.append(request)
            if handler:
                return handler(request)
            return httpx.Response(200, json={"path": request.url.path}, headers={"set-cookie": "core=value"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as core:
            verify = verify_password if verify_password is not None else (
                None if real_bcrypt else lambda password, hashed: (
                    password == FIXTURE_PASSWORD and hashed == FIXTURE_HASH
                )
            )
            app = gateway.create_app(
                dist, "http://127.0.0.1:18430", CORE_TOKEN, password_file, session_db,
                public_origin=origin, verify_password=verify, http_client=core,
                auth_workers=auth_workers, sse_recheck_interval=sse_recheck_interval,
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=(peer, 12345)), base_url=origin,
            ) as browser:
                yield app, browser, calls

    return make, password_file, session_db


def _csrf(response):
    return re.search(r'name="csrf" value="([^"]+)"', response.text)[1]


async def _login(client, *, password=FIXTURE_PASSWORD, remember=True, target="/", headers=None):
    nonce = _csrf(await client.get("/login"))
    form = {"csrf": nonce, "username": "admin", "password": password, "next": target}
    if remember:
        form["remember"] = "1"
    return await client.post("/login", data=form, headers=headers)


def _sessions(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute("SELECT * FROM sessions").fetchall()


def _security_headers(response, cache=None):
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "same-origin"
    if cache:
        assert response.headers["cache-control"] == cache


def _asgi_scope(client, path, spec_version="2.3"):
    return {
        "type": "http", "asgi": {"version": "3.0", "spec_version": spec_version},
        "http_version": "1.1", "method": "GET", "scheme": "https", "path": path,
        "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "headers": [(b"cookie", f"{SESSION_COOKIE}={client.cookies[SESSION_COOKIE]}".encode())],
        "client": ("127.0.0.1", 12345), "server": ("agent.example.test", 443),
    }


async def test_unauthenticated_requests_do_not_reach_core(gateway_app):
    make, password_file, _ = gateway_app
    password_file.unlink()
    async with make() as (_, client, calls):
        assert (await client.get("/")).headers["location"] == "/login?next=%2F"
        nav = await client.head("/home?filter=a%2Fb")
        assert nav.status_code == 303
        assert parse_qs(urlsplit(nav.headers["location"]).query) == {"next": ["/home?filter=a%2Fb"]}
        for method, path in [("GET", BASE + "/overview"), ("PROPFIND", "/api/unknown"), ("GET", "/api")]:
            response = await client.request(method, path)
            assert response.status_code == 401
            assert response.json() == {
                "code": "unauthorized", "message": "登录已失效，请重新登录", "login": "/login",
            }
            assert "www-authenticate" not in response.headers
            _security_headers(response, "no-store")
        asset = await client.get("/assets/console.js")
        assert asset.status_code == 401 and "ready" not in asset.text
        _security_headers(asset)
        health = await client.get("/_health")
        assert health.status_code == 200 and health.json() == {"ok": True}
        _security_headers(health)
        assert not calls


@pytest.mark.parametrize("target", [
    "https://evil.com", "//evil.com", "/\\evil", "/%2Fevil.com", "/%5cevil", "/\r\n/evil",
])
async def test_login_rejects_unsafe_next(gateway_app, target):
    make, _, _ = gateway_app
    async with make() as (_, client, _):
        page = await client.get("/login", params={"next": target})
        assert 'name="next" value="/"' in page.text
        response = await _login(client, target=target)
        assert response.status_code == 303 and response.headers["location"] == "/"
        response = await client.get("/login", params={"next": target})
        assert response.status_code == 303 and response.headers["location"] == "/"


async def test_csrf_and_persistent_session_storage(gateway_app):
    make, _, db = gateway_app
    async with make() as (_, client, _):
        page = await client.get("/login", params={"next": '/asks?q="&open=1'})
        csrf_header = page.headers["set-cookie"]
        assert CSRF_COOKIE in csrf_header and "HttpOnly" in csrf_header and "Secure" in csrf_header
        assert "Path=/" in csrf_header and "SameSite=strict" in csrf_header
        assert "Hypo-Bot 控制台" in page.text
        assert 'autocomplete="username" value="admin"' in page.text
        assert 'name="remember" value="1" checked' in page.text
        assert 'name="next" value="/asks?q=&quot;&amp;open=1"' in page.text
        _security_headers(page, "no-store")

        form = {"username": "admin", "password": FIXTURE_PASSWORD}
        for csrf in ({}, {"csrf": "wrong"}):
            assert (await client.post("/login", data=form | csrf)).status_code == 403
        nonce = _csrf(page)
        client.cookies.clear()
        assert (await client.post("/login", data=form | {"csrf": nonce})).status_code == 403

        response = await _login(client, target="/asks?open=1")
        assert response.status_code == 303 and response.headers["location"] == "/asks?open=1"
        _security_headers(response, "no-store")
        cookie = next(value for value in response.headers.get_list("set-cookie") if value.startswith(SESSION_COOKIE))
        for attribute in ("HttpOnly", "SameSite=lax", "Secure", "Path=/", "Max-Age=2592000"):
            assert attribute in cookie
        assert "Domain=" not in cookie
        assert CSRF_COOKIE not in client.cookies
        token = client.cookies[SESSION_COOKIE]
        [(token_hash, csrf_token, fingerprint, created, expires, persistent)] = _sessions(db)
        assert token_hash == hashlib.sha256(token.encode()).hexdigest()
        assert csrf_token and csrf_token != token
        assert fingerprint == hashlib.sha256(b"admin" + FIXTURE_HASH).hexdigest()
        assert expires - created == 30 * 86400 and persistent == 1
        assert token.encode() not in db.read_bytes()
        assert stat.S_IMODE(db.stat().st_mode) == 0o600
        assert stat.S_IMODE(db.parent.stat().st_mode) == 0o700
        assert (await client.get("/login", params={"next": "/asks"})).headers["location"] == "/asks"


async def test_http_browser_session_expires_and_is_purged_on_login(gateway_app, monkeypatch):
    make, _, db_path = gateway_app
    async with make(origin="http://agent.test") as (_, client, _):
        response = await _login(client, remember=False)
        cookie = response.headers.get_list("set-cookie")[0]
        assert response.status_code == 303
        assert cookie.startswith("hypo-agent-console=")
        assert "Secure" not in cookie and "Max-Age" not in cookie and "expires" not in cookie.lower()
        [(token_hash, _, _, created, expires, persistent)] = _sessions(db_path)
        assert expires - created == 8 * 3600 and persistent == 0
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("UPDATE sessions SET expires_at = 0 WHERE token_hash = ?", (token_hash,))
        connect = sqlite3.connect
        reader_calls, statements = [], []

        def traced_connect(path, **kwargs):
            db = connect(path, **kwargs)
            if kwargs.get('uri') and path.endswith('?mode=ro'):
                reader_calls.append(path)
                db.set_trace_callback(lambda sql: statements.append(sql.split(maxsplit=1)[0]))
            return db

        monkeypatch.setattr(gateway.sqlite3, 'connect', traced_connect)
        for _ in range(3):
            assert (await client.get(BASE + "/overview")).status_code == 401
        assert len(reader_calls) == 1
        assert statements == ["SELECT"] * 3
        assert len(_sessions(db_path)) == 1
        assert (await _login(client, remember=False)).status_code == 303
        assert all(row[0] != token_hash for row in _sessions(db_path))


@pytest.mark.parametrize("peer,trusted", [("127.0.0.1", True), ("::1", True), ("192.0.2.1", False)])
async def test_failed_logins_are_limited_per_client(gateway_app, peer, trusted):
    make, _, _ = gateway_app
    async with make(peer=peer) as (_, client, _):
        first_ip = {"X-Real-IP": "198.51.100.1"}
        for _ in range(10):
            response = await _login(client, password="wrong", headers=first_ip)
            assert response.status_code == 401 and "用户名或密码错误" in response.text
        limited = await _login(client, headers=first_ip)
        assert limited.status_code == 429 and "登录失败次数过多" in limited.text
        other = await _login(client, headers={"X-Real-IP": "198.51.100.2"})
        assert other.status_code == (303 if trusted else 429)


async def test_failed_login_window_expires(gateway_app, monkeypatch):
    make, _, _ = gateway_app
    clock = [1000.0]

    class Clock:
        monotonic = staticmethod(lambda: clock[0])
        time = staticmethod(gateway.time.time)

    monkeypatch.setattr(gateway, "time", Clock)
    async with make() as (_, client, _):
        for _ in range(10):
            assert (await _login(client, password="wrong")).status_code == 401
        clock[0] += 299
        assert (await _login(client)).status_code == 429
        clock[0] += 1
        assert (await _login(client)).status_code == 303


async def test_password_rotation_rejects_existing_sessions(gateway_app):
    make, password_file, _ = gateway_app
    async with make() as (_, client, calls):
        assert (await _login(client)).status_code == 303
        assert (await client.get(BASE + "/overview")).status_code == 200
        password_file.write_bytes(b"rotated-fixture-bcrypt\n")
        assert (await client.get(BASE + "/overview")).status_code == 401
        assert (await client.get("/home")).status_code == 303
        assert len(calls) == 1


@pytest.mark.parametrize("path", ["/overview", "/reports"])
async def test_authenticated_proxy_replaces_browser_credentials(gateway_app, path):
    make, _, _ = gateway_app
    async with make() as (_, client, calls):
        assert (await _login(client)).status_code == 303
        response = await client.get(
            BASE + path + "?a=1&a=x%2Fy&b=hello+world",
            headers={"Authorization": "Bearer browser-value", "Host": "browser.test", "Cookie": (
                f"{SESSION_COOKIE}={client.cookies[SESSION_COOKIE]}; other=browser-value"
            )},
        )
        assert response.status_code == 200 and response.json() == {"path": "/v1/console" + path}
        _security_headers(response, "no-store")
        assert "set-cookie" not in response.headers
        upstream, = calls
        assert upstream.headers["authorization"] == "Bearer " + CORE_TOKEN
        assert upstream.headers["host"] == "127.0.0.1:18430"
        assert "cookie" not in upstream.headers
        assert upstream.url.query == b"a=1&a=x%2Fy&b=hello+world"


@pytest.mark.parametrize("method,path", [
    ("HEAD", BASE + "/overview"),
    ("GET", BASE + "/say"),
    ("POST", BASE + "/overview"),
    ("GET", BASE + "/traces/a:b"),
    ("GET", BASE + "/reports/２０２６/11/27/day.md"),
    ("GET", BASE + "/reports/2026/11/27/dot..dot.md"),
    ("GET", BASE + "/reports/2026/11/%2e%2e/27/day.md"),
    ("GET", BASE + "/reports/2026/11/%252e%252e/27/day.md"),
    ("GET", BASE + "/traces%2F%2Fentry"),
    ("GET", BASE + "/traces//entry"),
    ("DELETE", BASE + "/asks/ask_example"),
    ("GET", BASE + "/smarthome/timeline"),
    ("GET", "/api/core/v1/other"),
    ("GET", "/api/sim/example/v1/simulate/presets"),
])
async def test_proxy_allowlist_rejects_invalid_methods_paths_and_traversal(gateway_app, method, path):
    make, _, _ = gateway_app
    async with make() as (_, client, calls):
        await _login(client)
        response = await client.request(method, path)
        assert response.status_code == 404
        if method != "HEAD":
            assert response.json() == {"code": "not_found", "message": "没有这个接口", "retryable": False}
        assert not calls
        _security_headers(response, "no-store")


@pytest.mark.parametrize("normalized", [False, True])
async def test_proxy_rejects_literal_dot_segments_in_original_request(gateway_app, normalized):
    make, _, _ = gateway_app
    async with make() as (app, client, calls):
        await _login(client)
        # HTTP clients can normalize literal dot segments before sending; deliver the original to ASGI.
        unnormalized = BASE + "/asks/../overview"
        scope = _asgi_scope(client, BASE + "/overview" if normalized else unnormalized)
        scope["raw_path"] = unnormalized.encode()
        sent = asyncio.Queue()
        await app(scope, asyncio.Queue().get, sent.put)
        assert (await sent.get())["status"] == 404
        assert not calls


async def test_mutations_check_origin_and_forward_body(gateway_app):
    make, _, _ = gateway_app
    async with make() as (_, client, calls):
        await _login(client)
        say = BASE + "/say"
        ask = BASE + "/asks/ask_example/answer"
        knowledge = BASE + "/knowledge/kn_example/confirm"
        for method, path in [("POST", say), ("POST", ask), ("POST", knowledge)]:
            assert (await client.request(method, path, headers={"Origin": "https://evil.test"})).status_code == 403
            assert (await client.request(method, path, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
            assert (await client.request(method, path, headers={"Sec-Fetch-Site": "same-site"})).status_code == 403
            assert (await client.request(method, path)).status_code == 403
        assert not calls
        response = await client.post(say, headers={"Origin": ORIGIN}, json={"text": "你好"})
        assert response.status_code == 200
        assert json.loads(calls[0].content) == {"text": "你好"}
        assert calls[0].headers["content-type"] == "application/json"
        for method, path in [("POST", ask), ("POST", knowledge)]:
            assert (await client.request(method, path, headers={"Sec-Fetch-Site": "same-origin"})).status_code == 200
        assert [call.url.path for call in calls] == [
            "/v1/console/say", "/v1/console/asks/ask_example/answer",
            "/v1/console/knowledge/kn_example/confirm",
        ]


async def test_oversize_streamed_body_and_upstream_failure(gateway_app):
    make, _, _ = gateway_app

    def offline(request):
        raise httpx.ConnectError("private upstream details", request=request)

    async def body():
        yield b"x" * gateway.MAX_BODY
        yield b"x"

    async with make(handler=offline) as (_, client, calls):
        await _login(client)
        response = await client.post(BASE + "/say", headers={"Origin": ORIGIN}, content=body())
        assert response.status_code == 413 and not calls
        response = await client.get(BASE + "/overview")
        assert response.status_code == 502
        assert response.json() == {"code": "unavailable", "message": "连不上核心服务", "retryable": True}
        assert len(calls) == 1
        _security_headers(response, "no-store")


class EventStream(httpx.AsyncByteStream):
    def __init__(self, block=False):
        self.closed = asyncio.Event()
        self.block = block

    async def __aiter__(self):
        yield b": connected\n\n"
        if self.block:
            await asyncio.Event().wait()
        yield b"event: journal\ndata: {}\n\n"

    async def aclose(self):
        await asyncio.sleep(0)
        self.closed.set()


@pytest.mark.parametrize("path", ["/stream", "/overview"])
async def test_sse_passthrough(gateway_app, path):
    make, _, _ = gateway_app
    stream = EventStream()

    def upstream(request):
        assert request.extensions["timeout"] == {"connect": 10., "read": None, "write": 10., "pool": 10.}
        return httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream; charset=utf-8"})

    async with make(handler=upstream) as (_, client, _):
        await _login(client)
        async with client.stream("GET", BASE + path) as response:
            assert response.status_code == 200
            assert response.headers["x-accel-buffering"] == "no"
            _security_headers(response, "no-cache")
            assert await response.aread() == b": connected\n\nevent: journal\ndata: {}\n\n"
        assert stream.closed.is_set()


@pytest.mark.parametrize("asgi_version", ["2.3", "2.4"])
async def test_sse_sends_first_chunk_and_closes_on_disconnect(gateway_app, asgi_version):
    make, _, _ = gateway_app
    stream = EventStream(block=True)

    def upstream(_request):
        return httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"})

    async with make(handler=upstream) as (app, client, _):
        await _login(client)
        scope = _asgi_scope(client, BASE + "/stream", asgi_version)
        received, sent = asyncio.Queue(), asyncio.Queue()
        await received.put({"type": "http.request", "body": b"", "more_body": False})
        task = asyncio.create_task(app(scope, received.get, sent.put))
        try:
            start = await asyncio.wait_for(sent.get(), 2)
            assert start["status"] == 200
            first_chunk = await asyncio.wait_for(sent.get(), 2)
            assert first_chunk["body"] == b": connected\n\n" and first_chunk["more_body"]
            assert not stream.closed.is_set()
            await received.put({"type": "http.disconnect"})
            await asyncio.wait_for(task, 2)
            assert stream.closed.is_set()
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


async def test_static_spa_files_and_sim_channels(gateway_app):
    make, _, _ = gateway_app
    async with make() as (_, client, calls):
        await _login(client)
        for route in ("/", "/home", "/asks", "/index.html"):
            response = await client.get(route)
            assert response.status_code == 200 and response.text == "<main>console</main>"
            assert response.headers["content-type"].startswith("text/html")
            _security_headers(response, "no-cache")
        asset = await client.get("/assets/console.js")
        assert asset.status_code == 200 and asset.text == "console.log('ready')"
        assert "javascript" in asset.headers["content-type"]
        _security_headers(asset, "private, max-age=31536000, immutable")
        assert asset.headers["vary"] == "Cookie"
        assert (await client.head("/assets/console.js")).content == b""
        for route in ("/assets/missing", "/assets/outside.txt", "/assets/%2e%2e/index.html"):
            assert (await client.get(route)).status_code == 404
        listing = await client.get("/api/sim-channels")
        assert listing.status_code == 200 and listing.json() == {"channels": []}
        _security_headers(listing, "no-store")
        assert not calls


async def test_real_bcrypt_fallback_end_to_end(gateway_app, monkeypatch):
    make, password_file, _ = gateway_app
    password = secrets.token_urlsafe(20)
    result = subprocess.run(
        ["/usr/bin/python3", "-I", "-c",
         "import bcrypt,sys; sys.stdout.buffer.write(bcrypt.hashpw(sys.stdin.buffer.read(), "
         "bcrypt.gensalt(rounds=4)))"],
        input=password.encode(), capture_output=True, check=True, env={}, timeout=5,
    )
    password_file.write_bytes(result.stdout + b"\n")

    original_import = builtins.__import__

    def import_without_bcrypt(name, *args, **kwargs):
        if name == "bcrypt":
            raise ModuleNotFoundError(name)
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_bcrypt)
    async with make(real_bcrypt=True) as (_, client, _):
        assert (await _login(client, password="wrong")).status_code == 401
        assert (await _login(client, password=password)).status_code == 303
        assert (await client.get(BASE + "/overview")).status_code == 200


async def test_logout_requires_same_origin_and_revokes_session(gateway_app):
    make, _, db = gateway_app
    async with make() as (_, client, calls):
        await _login(client)
        token = client.cookies[SESSION_COOKIE]
        assert (await client.post("/logout", headers={"Origin": "https://evil.test"})).status_code == 403
        assert len(_sessions(db)) == 1
        response = await client.post("/logout", headers={"Origin": ORIGIN})
        assert response.status_code == 303 and response.headers["location"] == "/login"
        assert "Max-Age=0" in response.headers["set-cookie"]
        assert SESSION_COOKIE not in client.cookies
        assert not _sessions(db)
        assert (await client.get(BASE + "/overview", headers={"Cookie": f"{SESSION_COOKIE}={token}"})).status_code == 401
        assert not calls


async def test_default_upstream_client_lifespan(tmp_path):
    app = gateway.create_app(
        tmp_path / "dist", "http://127.0.0.1:18430", CORE_TOKEN,
        tmp_path / "password.bcrypt", tmp_path / "state" / "sessions.sqlite3",
    )
    async with app.router.lifespan_context(app):
        upstream = app.state.core_client
        assert not upstream.is_closed
    assert upstream.is_closed


@pytest.mark.parametrize("override", [False, True])
def test_cli_config_and_env_defaults(tmp_path, monkeypatch, override):
    (tmp_path / "runtime.yaml").write_text("host: ::1\nport: 19998\nconsole_token: fixture-config-token\n")
    monkeypatch.setattr("sys.argv", ["gateway", "--config-dir", str(tmp_path)])
    monkeypatch.delenv("HYPO_CORE_URL", raising=False)
    monkeypatch.delenv("HYPO_CONSOLE_TOKEN", raising=False)
    if override:
        monkeypatch.setenv("HYPO_CORE_URL", "http://127.0.0.1:19999")
        monkeypatch.setenv("HYPO_CONSOLE_TOKEN", CORE_TOKEN)

    def create_app(dist, core_url, token, password_file, session_db, **settings):
        assert core_url == ("http://127.0.0.1:19999" if override else "http://[::1]:19998")
        assert token == (CORE_TOKEN if override else "fixture-config-token")
        assert settings == {"username": "admin", "public_origin": "http://127.0.0.1:18433"}
        assert dist.parts[-2:] == ("console_web", "dist")
        assert password_file.is_absolute() and session_db.is_absolute()
        return "app"

    runs = []
    monkeypatch.setattr(gateway, "create_app", create_app)
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: runs.append((app, kwargs)))
    gateway.main()
    assert runs == [("app", {"host": "127.0.0.1", "port": 18433, "proxy_headers": False, "workers": 1})]


async def test_sse_stops_and_closes_when_session_revoked_midstream(gateway_app):
    make, _, _ = gateway_app
    release_second = asyncio.Event()

    class ControlledStream(httpx.AsyncByteStream):
        def __init__(self):
            self.closed = asyncio.Event()

        async def __aiter__(self):
            yield b": connected\n\n"
            await release_second.wait()
            yield b"event: journal\ndata: {\"secret\": true}\n\n"

        async def aclose(self):
            await asyncio.sleep(0)
            self.closed.set()

    stream = ControlledStream()

    def upstream(_request):
        return httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"})

    async with make(handler=upstream, sse_recheck_interval=0.05) as (app, client, _):
        await _login(client)
        scope = _asgi_scope(client, BASE + "/stream")
        received, sent = asyncio.Queue(), asyncio.Queue()
        await received.put({"type": "http.request", "body": b"", "more_body": False})
        task = asyncio.create_task(app(scope, received.get, sent.put))
        try:
            start = await asyncio.wait_for(sent.get(), 2)
            assert start["status"] == 200
            first = await asyncio.wait_for(sent.get(), 2)
            assert first["body"] == b": connected\n\n"
            assert not stream.closed.is_set()

            # Revoke the session via logout while the SSE connection is open.
            assert (await client.post("/logout", headers={"Origin": ORIGIN})).status_code == 303
            await asyncio.wait_for(task, 2)
            assert stream.closed.is_set()

            # Even if upstream produces another chunk, it must never be delivered,
            # and the ASGI response must terminate cleanly with more_body=False.
            release_second.set()
            remaining = []
            while not sent.empty():
                remaining.append(sent.get_nowait())
            assert all(b"secret" not in msg.get("body", b"") for msg in remaining)
            assert remaining and remaining[-1] == {"type": "http.response.body", "body": b"", "more_body": False}
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


async def test_auth_pool_saturation_returns_429_without_blocking_authenticated_api(gateway_app):
    import threading

    make, _, _ = gateway_app
    entered = threading.Event()
    release = threading.Event()

    def slow_verify(password, hashed):
        if password == "slow-pass":
            entered.set()
            release.wait(timeout=5)
            return False
        return password == FIXTURE_PASSWORD and hashed == FIXTURE_HASH

    async with make(verify_password=slow_verify, auth_workers=1) as (_, client, _):
        await _login(client)
        token_cookie = client.cookies[SESSION_COOKIE]
        client.cookies.clear()
        page_slow = await client.get("/login")
        csrf_slow = _csrf(page_slow)
        slow_task = asyncio.create_task(
            client.post(
                "/login",
                data={"csrf": csrf_slow, "username": "admin", "password": "slow-pass", "next": "/"},
                headers={"X-Real-IP": "198.51.100.10"},
            )
        )
        try:
            await asyncio.wait_for(asyncio.to_thread(entered.wait), 2)
            # Second concurrent login gets 429 immediately while auth slot is saturated.
            overflow = await client.post(
                "/login",
                data={"csrf": csrf_slow, "username": "admin", "password": "other", "next": "/"},
                headers={"X-Real-IP": "198.51.100.11"},
            )
            assert overflow.status_code == 429
            # Meanwhile authenticated API request completes promptly without being blocked by auth pool.
            ok = await asyncio.wait_for(
                client.get(BASE + "/overview", headers={"Cookie": f"{SESSION_COOKIE}={token_cookie}"}),
                2,
            )
            assert ok.status_code == 200
        finally:
            release.set()
            await asyncio.wait_for(slow_task, 2)
