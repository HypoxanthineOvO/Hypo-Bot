"""Read Coding Watch's DSH index and reply through the local DSH Web RPC."""
import concurrent.futures
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException
from http.cookies import CookieError, SimpleCookie
import json
from pathlib import Path
import re
import subprocess
import threading
import time
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from pydantic import Field, model_validator

from . import ReadError
from .config import Settings, Strict

_DSH_WEB_URL_RE = re.compile(r"dsh web:\s+(http://(?:127\.0\.0\.1|\[::1\]):\d+/\?token=[A-Za-z0-9_.-]+)")


def read_launch_url_from_unit(unit: str) -> str | None:
    try:
        out = subprocess.run(
            ["journalctl", "--user", "-u", unit, "-n", "120", "--no-pager", "-o", "cat"],
            capture_output=True, text=True, timeout=4, check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    matches = _DSH_WEB_URL_RE.findall(out)
    return matches[-1] if matches else None


class CodingSessionsListArgs(Strict):
    query: str | None = None
    limit: int = Field(15, ge=1, le=50)


class CodingSessionReplyArgs(Strict):
    session_id: str | None = Field(None, min_length=1)
    session_query: str | None = Field(None, min_length=1)
    text: str = Field(min_length=1, max_length=8000)

    @model_validator(mode="after")
    def require_session(self):
        if not (self.session_id or self.session_query):
            raise ValueError("session_id or session_query is required")
        return self


def exchange_cookie(host, port, target, timeout):
    connection = HTTPConnection(host, port, timeout=timeout)
    try:
        connection.request("GET", target)
        with connection.getresponse() as response:
            if response.status not in (302, 303):
                raise ReadError("dsh_auth_unavailable")
            cookies = SimpleCookie()
            for name, value in response.getheaders():
                if name.lower() == "set-cookie":
                    cookies.load(value)
            return "; ".join(f"{item.key}={item.coded_value}" for item in cookies.values())
    finally:
        connection.close()


class LoopbackTransport(httpx.BaseTransport):
    def __init__(self, timeout):
        self.timeout = timeout

    def handle_request(self, request):
        # Keep auth headers out of HTTP library debug traces on RPC calls too.
        timeout = self.timeout
        ext_timeout = request.extensions.get("timeout")
        if isinstance(ext_timeout, dict):
            candidates = [v for k in ("read", "connect")
                          if isinstance((v := ext_timeout.get(k)), (int, float)) and v > 0]
            if candidates:
                timeout = min(self.timeout, *candidates)
        connection = HTTPConnection(request.url.host, request.url.port, timeout=timeout)
        try:
            headers = {k: v for k, v in request.headers.items() if k.lower() != "accept-encoding"}
            headers["Accept-Encoding"] = "identity"
            connection.request(request.method, request.url.raw_path.decode("ascii"),
                               body=request.read(), headers=headers)
            with connection.getresponse() as response:
                resp_headers = response.getheaders() if hasattr(response, "getheaders") else None
                return httpx.Response(response.status, headers=resp_headers, content=response.read())
        finally:
            connection.close()


def indexed_session(key, card):
    if not isinstance(card, dict):
        return None
    provider, session_id = card.get("provider"), card.get("session_id")
    if provider is None or session_id is None:
        # Coding Watch persists the host, provider and ID in a JSON array used as the key.
        try:
            identity = json.loads(key)
        except ValueError:
            return None
        if not isinstance(identity, list) or len(identity) != 3:
            return None
        _, provider, session_id = identity
    if provider != "dsh" or not isinstance(session_id, str) or not session_id:
        return None
    raw_title = card.get("title")
    title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else None
    question, updated = card.get("question"), card.get("updated_at")
    return {"session_id": session_id, "title": title,
            "last_question": question if isinstance(question, str) else "",
            "updated_at": updated if type(updated) in (int, float) else 0}


def projection_title(value):
    if not isinstance(value, dict):
        raise ReadError("dsh_rpc_unavailable")
    values = value.get("values", value)
    title = values.get("title") if isinstance(values, dict) else None
    if isinstance(title, dict):
        title = title.get("title")
    return title if isinstance(title, str) and title else None


def _match_rows(rows, query):
    needle = query.casefold()
    return [row for row in rows if any(
        needle in (row[field] or "").casefold() for field in ("title", "last_question", "session_id")
    )]


class DshSessions:
    _TITLE_CACHE_TTL_S = 300.0
    _MISS_CACHE_TTL_S = 60.0
    _PROJECTION_LIST_TIMEOUT_S = 2.5

    def __init__(self, settings: Settings, *, http_transport=None, cookie_provider=None):
        self.settings = settings
        self.http_transport = http_transport
        self.cookie_provider = cookie_provider or exchange_cookie
        self._title_cache: dict[str, tuple[float | int, str | None, float]] = {}
        self._cache_lock = threading.Lock()

    @contextmanager
    def connection(self):
        path = self.settings.dsh_device_launch_file
        unit = self.settings.dsh_service_unit
        if not path and not unit:
            raise ReadError("dsh_not_configured", 503)
        raw_url = None
        if path:
            try:
                launch = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
                raw_url = launch["url"]
            except (OSError, TypeError, KeyError, ValueError, AttributeError):
                raw_url = None
        if not raw_url and unit:
            raw_url = read_launch_url_from_unit(unit)
        try:
            if not isinstance(raw_url, str) or not raw_url:
                raise ValueError
            url = urlsplit(raw_url)
            if (url.scheme != "http" or url.hostname not in ("127.0.0.1", "::1")
                    or url.username is not None or url.fragment or url.port == 0):
                raise ValueError
            target = url.path or "/"
            if url.query:
                target += "?" + url.query
        except (OSError, TypeError, KeyError, ValueError, AttributeError):
            raise ReadError("dsh_launch_unavailable") from None
        try:
            cookie = self.cookie_provider(url.hostname, url.port or 80, target, self.settings.dsh_timeout_s)
        except (OSError, ValueError, HTTPException, CookieError):
            raise ReadError("dsh_auth_unavailable") from None
        if not cookie:
            raise ReadError("dsh_auth_unavailable")
        origin = f"{url.scheme}://{url.netloc}"
        with httpx.Client(base_url=origin, headers={"Cookie": cookie}, trust_env=False,
                          follow_redirects=False, timeout=self.settings.dsh_timeout_s,
                          transport=self.http_transport or LoopbackTransport(self.settings.dsh_timeout_s)) as client:
            yield client

    def rpc(self, client, method, request, *, timeout: float | None = None):
        target = f"session/{method}"
        rpc_id = uuid4().hex
        try:
            post_kwargs = {
                "json": {
                    "type": "client-request", "rpcId": rpc_id, "method": target,
                    "payload": {"args": {"request": request}},
                }
            }
            if timeout is not None:
                post_kwargs["timeout"] = timeout
            response = client.post(f"/api/{target}", **post_kwargs)
            response.raise_for_status()
            body = response.json()
            if body["type"] != "server-response" or body["rpcId"] != rpc_id:
                raise ValueError
            result = body["result"]
            if result["ok"] is True:
                return result["value"]
            code = result["error"]["code"]
        except (OSError, HTTPException, httpx.HTTPError, httpx.InvalidURL, KeyError, TypeError, ValueError):
            raise ReadError("dsh_rpc_unavailable") from None
        if code == "session/not-found":
            raise ReadError("dsh_session_not_found", 404)
        raise ReadError("dsh_rpc_unavailable")

    def index(self):
        path = self.settings.coding_watch_state_file
        if not path:
            raise ReadError("dsh_watch_not_configured", 503)
        try:
            cards = json.loads(Path(path).expanduser().read_text(encoding="utf-8")).get("active_cards", {})
            if not isinstance(cards, dict):
                raise ValueError
        except FileNotFoundError:
            return []
        except (OSError, ValueError, AttributeError):
            raise ReadError("dsh_watch_unavailable") from None
        rows = [row for key, card in cards.items() if (row := indexed_session(key, card)) is not None]
        rows.sort(key=lambda row: row["updated_at"], reverse=True)
        unique = {}
        for row in rows:
            unique.setdefault(row["session_id"], row)
        return list(unique.values())

    def _apply_cached_titles(self, rows):
        now_mono = time.monotonic()
        uncached = []
        with self._cache_lock:
            for row in rows:
                if row.get("title") is not None:
                    continue
                entry = self._title_cache.get(row["session_id"])
                if entry and entry[0] == row["updated_at"] and now_mono < entry[2]:
                    row["title"] = entry[1]
                    continue
                uncached.append(row)
        return uncached

    def projections(self, client, rows):
        if not rows:
            return []
        uncached = self._apply_cached_titles(rows)
        if not uncached:
            return rows

        per_call_timeout = min(self.settings.dsh_timeout_s, self._PROJECTION_LIST_TIMEOUT_S)
        budget = min(max(self.settings.dsh_timeout_s - 2.0, 2.0), 4.5)

        def enrich(row):
            try:
                value = self.rpc(client, "projections", {"sessionId": row["session_id"]}, timeout=per_call_timeout)
                title = projection_title(value)
                row["title"] = title
                ttl = self._TITLE_CACHE_TTL_S if title else self._MISS_CACHE_TTL_S
                with self._cache_lock:
                    self._title_cache[row["session_id"]] = (row["updated_at"], title, time.monotonic() + ttl)
            except ReadError:
                with self._cache_lock:
                    self._title_cache[row["session_id"]] = (
                        row["updated_at"], row.get("title"), time.monotonic() + self._MISS_CACHE_TTL_S
                    )
            return row

        pool = ThreadPoolExecutor(max_workers=min(8, len(uncached)))
        try:
            future_map = {pool.submit(enrich, row): row for row in uncached}
            _, not_done = concurrent.futures.wait(future_map, timeout=budget)
            if not_done:
                miss_until = time.monotonic() + self._MISS_CACHE_TTL_S
                with self._cache_lock:
                    for fut in not_done:
                        row = future_map[fut]
                        self._title_cache.setdefault(
                            row["session_id"], (row["updated_at"], row.get("title"), miss_until)
                        )
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return rows

    def search(self, client, rows, query):
        return _match_rows(self.projections(client, rows), query)

    def list(self, args: CodingSessionsListArgs):
        rows = self.index()
        if not rows:
            return {"sessions": [], "total": 0}
        if args.query:
            if self._apply_cached_titles(rows):
                with self.connection() as client:
                    rows = self.search(client, rows, args.query)
            else:
                rows = _match_rows(rows, args.query)
            return {"sessions": rows[:args.limit], "total": len(rows)}
        page = rows[:args.limit]
        if self._apply_cached_titles(page):
            with self.connection() as client:
                self.projections(client, page)
        return {"sessions": page, "total": len(rows)}

    def reply(self, args: CodingSessionReplyArgs, cap_id: str):
        rows = self.index() if args.session_id is None else []
        if args.session_id is None and not rows:
            raise ReadError("dsh_session_not_found", 404)
        with self.connection() as client:
            if args.session_id is None:
                # Snapshot once. A timed-out worker can still finish after the wait budget.
                resolved = [row.copy() for row in self.projections(client, rows)]
                matches = _match_rows(resolved, args.session_query)
                incomplete = len(resolved) != len(rows) or any(not row["title"] for row in resolved)
                if incomplete or len(matches) > 1:
                    candidates = [{"session_id": row["session_id"], "title": row["title"]} for row in matches]
                    details = {"candidates": candidates}
                    if incomplete:
                        details["require_session_id"] = True
                    raise ReadError("dsh_session_ambiguous", 409, details=details)
                if not matches:
                    raise ReadError("dsh_session_not_found", 404)
                session = matches[0]
                session_id, title = session["session_id"], session["title"]
            else:
                session_id = args.session_id
                value = self.rpc(client, "projections", {"sessionId": session_id})
                if value is None:
                    raise ReadError("dsh_session_not_found", 404)
                title = projection_title(value)
            try:
                receipt = self.rpc(client, "prompt", {
                    "sessionId": session_id, "requestId": cap_id,
                    "content": [{"type": "text", "text": args.text}], "mode": "queue",
                })
            except ReadError as exc:
                if exc.status == 404:
                    raise
                raise ReadError("dsh_prompt_unconfirmed", uncertain=True) from None
        if not isinstance(receipt, dict) or receipt.get("accepted") is not True:
            raise ReadError("dsh_prompt_unconfirmed", uncertain=True)
        return {"ok": True, "session_id": session_id, "title": title,
                "accepted": True, "sent_text": args.text}
