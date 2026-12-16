"""Serve the console and its limited same-origin API on the local Core listener."""
import ipaddress
from pathlib import Path
import re
from urllib.parse import urlsplit

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from hypo_agent.config.loader import REPO_DIR
from hypo_agent.console.gateway import (
    CORE_ALLOW, CORE_PREFIX, MAX_BODY, _BodyTooLarge, _forbidden, _is_api,
    _is_same_origin, _not_found, _read_body, _SecurityHeaders, _serve_file,
)

SIM_ROUTE = re.compile(r"/api/sim/([A-Za-z0-9][A-Za-z0-9_.-]*)/v1/simulate(/presets)?")
RESERVED = {"api", "v1", "mcp", "health", "docs", "redoc", "openapi.json"}


def dist_directory(runtime, override=None):
    configured = override if override is not None else runtime.console_dist_dir
    directory = Path(configured or REPO_DIR / "console_web" / "dist").expanduser().resolve()
    return directory if (directory / "index.html").is_file() else None


def is_loopback(host):
    if host == "localhost":
        return True
    try:
        return "%" not in host and ipaddress.ip_address(host).is_loopback
    except (TypeError, ValueError):
        return False


def local_request(request):
    try:
        authority = urlsplit("//" + request.headers.get("host", ""))
        if (not authority.hostname or not is_loopback(authority.hostname) or authority.username is not None
                or authority.path or authority.query or authority.fragment):
            return False
    except ValueError:
        return False
    if not request.client or not is_loopback(request.client.host):
        return False
    if any(key.startswith("x-forwarded-") or key in {"forwarded", "x-real-ip"} for key in request.headers):
        return False
    origin = f"{request.url.scheme}://{request.headers['host']}"
    if request.headers.get("sec-fetch-site") == "cross-site":
        return False
    if "origin" in request.headers and request.headers["origin"] != origin:
        return False
    return request.method == "GET" or _is_same_origin(request, origin)


def local_http_url(value):
    try:
        url = httpx.URL(value)
        if (url.scheme in {"http", "https"} and is_loopback(url.host)
                and not url.userinfo and not url.query and not url.fragment):
            return url
    except httpx.InvalidURL:
        pass
    return None


class EmbeddedConsole:
    def __init__(self, app, ctx):
        self.app = app
        self.ctx = ctx

    def simulated_channels(self):
        return {
            channel.id: (channel, url)
            for channel in self.ctx.config.current.channels.channels
            if channel.enabled and channel.kind == "simulated"
            and (url := local_http_url(channel.endpoint)) is not None
        }

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not _is_api(scope["path"]):
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        path, method = scope["path"], request.method
        pattern = CORE_ALLOW.get(method)
        core_route = bool(pattern and pattern.fullmatch(path))
        list_route = path == "/api/sim-channels" and method == "GET"
        match = SIM_ROUTE.fullmatch(path)
        sim_route = bool(match and method == ("GET" if match[2] else "POST"))
        if not (core_route or list_route or sim_route):
            await self.app(scope, receive, send)
            return
        if ".." in path or "//" in path:
            response = _not_found()
        elif not local_request(request):
            response = _forbidden()
        elif core_route:
            target = path.removeprefix(CORE_PREFIX)
            await self.app({**scope, "path": target, "raw_path": target.encode(),
                            "hypo.local_console": True}, receive, send)
            return
        elif list_route:
            response = JSONResponse({"channels": list(self.simulated_channels())})
        else:
            response = await self.simulate(request, match[1], match[2] or "")
        await response(scope, receive, send)

    async def simulate(self, request, name, suffix):
        entry = self.simulated_channels().get(name)
        if entry is None:
            return _not_found()
        channel, url = entry
        try:
            body = await _read_body(request, MAX_BODY)
        except _BodyTooLarge:
            return JSONResponse({"message": "请求内容过大"}, 413)
        except ClientDisconnect:
            return JSONResponse({"message": "连接已断开"}, 400)
        target = str(url).rstrip("/") + "/v1/simulate" + suffix
        try:
            upstream = await self.ctx.loopback_http.request(
                request.method, target, content=body, headers={
                    "Authorization": f"Bearer {channel.token}",
                    "Content-Type": "application/json",
                }, follow_redirects=False,
            )
            return JSONResponse(upstream.json(), status_code=upstream.status_code)
        except (httpx.HTTPError, ValueError):
            return JSONResponse({"message": "连不上模拟渠道"}, 502)


def install_console(app, ctx, override=None):
    directory = dist_directory(ctx.config.current.runtime, override)
    if directory is None:
        return

    app.add_middleware(EmbeddedConsole, ctx=ctx)
    app.add_middleware(_SecurityHeaders)

    @app.api_route("/{console_path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def console(console_path: str, request: Request):
        if console_path.split("/", 1)[0] in RESERVED:
            return _not_found()
        html = not console_path or "text/html" in request.headers.get("accept", "").lower()
        return await run_in_threadpool(_serve_file, directory, "/" + console_path, spa_fallback=html)
