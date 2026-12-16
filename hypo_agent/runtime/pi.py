"""D4 client for the loopback or Unix Socket Pi Host."""
from __future__ import annotations

import asyncio
from weakref import WeakValueDictionary
import hashlib
import json
import logging
import os
import re
import stat
import sys
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx
from pydantic import ValidationError

from hypo_agent.nodes.tool_notes import TOOL_NOTES, TOOLS_BY_KIND
from hypo_agent.schema import AgentError, SessionEvent, TOOL_MODELS
from hypo_agent.tools.mcp_schema import model_input
from hypo_agent.voice_turn import is_voice_turn

REF = re.compile(r"pi_[a-f0-9]{32}\Z")
PAGE_SIZE = 256
HOST_LOG_MAX_BYTES = 1024 * 1024
log = logging.getLogger(__name__)


def unavailable():
    return AgentError("unavailable", "Pi Host 暂时不可用或返回了不完整的数据", True)


class PiHostClient:
    def __init__(self, ctx, http=None):
        self.ctx = ctx
        cfg = ctx.config.current.runtime
        self.directory = Path(cfg.pi_sessions_dir or ctx.store.path / "pi-sessions").expanduser().resolve()
        self.socket = (Path(cfg.pi_socket or self.directory / "host.sock").expanduser().resolve()
                       if cfg.pi_socket or not cfg.pi_endpoint else None)
        self.endpoint = cfg.pi_endpoint.rstrip("/") if cfg.pi_endpoint else "http://127.0.0.1"
        self.owned = http is None
        self.http = http if http is not None else self.new_http()
        self._pool_lock = asyncio.Lock()
        self._pool_users = {}
        self.child = None
        self._log_task = None

    def new_http(self, *, short_lived=False):
        limits = httpx.Limits(max_connections=1, max_keepalive_connections=0) if short_lived else httpx.Limits(
            max_connections=100, max_keepalive_connections=20)
        return httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=str(self.socket), limits=limits, trust_env=False),
            base_url=self.endpoint, trust_env=False, timeout=5,
        )

    def headers(self):
        try:
            token = os.environ.get("HYPO_PI_HOST_TOKEN")
            if not token:
                fd = os.open(self.directory / "host.key", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "r", encoding="ascii") as stream:
                    info = os.fstat(stream.fileno())
                    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                            or stat.S_IMODE(info.st_mode) != 0o600):
                        raise ValueError
                    token = stream.read(257).strip()
            if not re.fullmatch(r"[a-zA-Z0-9_-]{32,256}", token):
                raise ValueError
        except (OSError, ValueError):
            raise unavailable() from None
        return {"Authorization": "Bearer " + token}

    async def request(self, method, path, *, json_body=None, allow_missing=False, timeout=None, health=False):
        if health:
            async with self.new_http(short_lived=True) as http:
                return await self._request(http, method, path, json_body, allow_missing, timeout)
        http = self.http
        self._pool_users[http] = self._pool_users.get(http, 0) + 1
        try:
            return await self._request(http, method, path, json_body, allow_missing, timeout)
        finally:
            self._pool_users[http] -= 1
            if not self._pool_users[http]:
                del self._pool_users[http]
                if http is not self.http:
                    await http.aclose()

    async def _request(self, http, method, path, json_body, allow_missing, timeout):
        try:
            headers = {} if path == "/health" else self.headers()
            options = {} if timeout is None else {"timeout": timeout}
            response = await http.request(method, path, json=json_body, headers=headers, **options)
            if response.status_code == 404 and allow_missing:
                return None
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            # Response bodies, URLs and authorization headers may contain private data.
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            log.warning("Pi Host request failed (%s)", type(exc).__name__, extra={"error_type": type(exc).__name__,
                        "http_method": method, "http_status": status, "pool_reset": isinstance(exc, httpx.PoolTimeout)})
            if isinstance(exc, httpx.PoolTimeout) and self.owned:
                async with self._pool_lock:
                    if http is self.http:
                        self.http = self.new_http()
            raise unavailable() from None
        if not isinstance(data, dict):
            raise unavailable()
        return data

    async def probe(self):
        return await self.request("GET", "/health", timeout=.5, health=True) == {"ok": True, "backend": "pi"}

    @staticmethod
    def _open_host_log(path):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("Pi Host log must be a regular file")
            os.fchmod(fd, 0o600)
            return os.fdopen(fd, "ab", buffering=0)
        except BaseException:
            os.close(fd)
            raise

    @classmethod
    async def _drain_host_log(cls, reader, path, stream):
        try:
            while chunk := await reader.read(64 * 1024):
                if stream is None:
                    continue
                try:
                    if stream.tell() + len(chunk) > HOST_LOG_MAX_BYTES:
                        stream.close()
                        path.replace(path.with_suffix(".log.1"))
                        stream = cls._open_host_log(path)
                    stream.write(chunk)
                except OSError:
                    stream.close()
                    stream = None
                    log.warning("Pi Host log is unavailable")
        finally:
            if stream is not None:
                stream.close()

    async def start(self):
        cfg = self.ctx.config.current.runtime
        if not cfg.pi_auto_start:
            return
        try:
            if await self.probe():
                return
        except AgentError:
            pass
        env = dict(os.environ, HYPO_PI_PYTHON=sys.executable, HYPO_PI_SESSIONS_DIR=str(self.directory),
                   HYPO_PI_SKILLS_DIR=str(Path(cfg.pi_skills_dir).expanduser().resolve()))
        if cfg.auth_path:
            env["HYPO_PI_AUTH_PATH"] = str(Path(cfg.auth_path).expanduser().resolve())
        if cfg.pi_dynamic_skills_dir:
            env["HYPO_PI_DYNAMIC_SKILLS_DIR"] = str(Path(cfg.pi_dynamic_skills_dir).expanduser().absolute())
        env.pop("HYPO_PI_SOCKET", None)
        env.pop("HYPO_PI_PORT", None)
        if self.socket:
            env["HYPO_PI_SOCKET"] = str(self.socket)
        else:
            env["HYPO_PI_PORT"] = str(urlsplit(cfg.pi_endpoint).port)
        fallback_models = list(cfg.pi_fallback_models) if cfg.pi_fallback_models else (
            [cfg.pi_fallback_model] if cfg.pi_fallback_model else []
        )
        compat_payload = [
            {
                "name": item.name,
                "api": item.api,
                "base_url": item.base_url,
                **({"api_key_env": item.api_key_env} if item.api_key_env else {}),
                **({"api_key_file": str(Path(item.api_key_file).expanduser().resolve())} if item.api_key_file else {}),
                "models": list(item.models),
                "reasoning": item.reasoning,
                "context_window": item.context_window,
                "max_tokens": item.max_tokens,
            }
            for item in cfg.pi_compat_providers
        ]
        direct_hosts = [
            host
            for item in cfg.pi_compat_providers
            if item.direct and (host := urlsplit(item.base_url).hostname)
        ]
        if direct_hosts:
            existing_no_proxy = env.get("NO_PROXY") or env.get("no_proxy") or ""
            merged_no_proxy = list(dict.fromkeys(
                [*(part.strip() for part in existing_no_proxy.split(",") if part.strip()), *direct_hosts]
            ))
            env["NO_PROXY"] = ",".join(merged_no_proxy)
            env["no_proxy"] = env["NO_PROXY"]
        for name, value in {
            "HYPO_PI_CPA_BASE_URL": cfg.pi_cpa_base_url,
            "HYPO_PI_CPA_KEY_FILE": cfg.pi_cpa_key_file,
            "HYPO_PI_OFFICE_COMMANDS_FILE": cfg.pi_office_commands_file,
            "HYPO_PI_CPA_MODELS": ",".join(cfg.pi_cpa_models),
            "HYPO_PI_CLAUDE_BASE_URL": cfg.pi_claude_base_url,
            "HYPO_PI_CLAUDE_KEY_FILE": cfg.pi_claude_key_file,
            "HYPO_PI_CLAUDE_MODELS": ",".join(cfg.pi_claude_models),
            "HYPO_PI_COMPAT_PROVIDERS": json.dumps(compat_payload, ensure_ascii=False) if compat_payload else None,
            "HYPO_PI_FALLBACK_MODEL": fallback_models[0] if fallback_models else cfg.pi_fallback_model,
            "HYPO_PI_FALLBACK_MODELS": ",".join(fallback_models) if fallback_models else None,
            "HYPO_PI_AGY_BINARY": cfg.pi_agy_binary,
            "HYPO_PI_ACP_SILENCE_MS": str(int(cfg.pi_acp_silence_s * 1000)),
            "HYPO_PI_ACP_PROVIDERS": json.dumps(
                [{**provider.model_dump(), "binary": str(Path(provider.binary).expanduser())
                  if provider.binary.startswith("~") else provider.binary} for provider in cfg.acp_providers], ensure_ascii=False,
            ) if cfg.acp_providers else None,
        }.items():
            if value:
                env[name] = str(Path(value).expanduser().resolve()) if name.endswith("_FILE") else value
        script = Path(__file__).resolve().parents[2] / "scripts/start-pi-host.sh"
        log_path = self.directory.parent / "logs" / "pi_host.log"
        try:
            stream = self._open_host_log(log_path)
        except OSError:
            stream = None
        try:
            try:
                self.child = await asyncio.create_subprocess_exec(str(script), env=env,
                    stdout=asyncio.subprocess.PIPE if stream else asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.STDOUT if stream else asyncio.subprocess.DEVNULL)
            except BaseException:
                if stream is not None:
                    stream.close()
                raise
            if stream is not None:
                self._log_task = asyncio.create_task(self._drain_host_log(self.child.stdout, log_path, stream))
            async with asyncio.timeout(10):
                while True:
                    try:
                        if await self.probe():
                            return
                    except AgentError:
                        pass
                    if self.child.returncode is not None:
                        raise unavailable()
                    await asyncio.sleep(.05)
        except (OSError, TimeoutError):
            raise unavailable() from None

    async def stop(self):
        if self.child is not None and self.child.returncode is None:
            self.child.terminate()
            try:
                await asyncio.wait_for(self.child.wait(), timeout=3)
            except TimeoutError:
                self.child.kill()
                await self.child.wait()
        if self._log_task is not None:
            try:
                await asyncio.wait_for(self._log_task, timeout=1)
            except TimeoutError:
                pass
            self._log_task = None
        if self.owned:
            await self.http.aclose()


class PiSessions:
    name = "pi"
    implementation = "real"
    tools_via = "mcp"
    refresh_bootstrap = True
    ensure_checks_status = True
    manages_node_tokens = True

    def __init__(self, ctx, http=None):
        self.ctx = ctx
        self.client = PiHostClient(ctx, http=http)
        self.locks = WeakValueDictionary()
        self.generations = {}

    async def start(self):
        await self.client.start()

    async def stop(self):
        await self.client.stop()

    async def probe(self):
        return await self.client.probe()

    def _lock(self, node_id):
        return self.locks.setdefault(node_id, asyncio.Lock())

    @staticmethod
    def _path(ref, tail):
        return f"/v1/sessions/{quote(ref, safe='')}/{tail}"

    async def ensure(self, node, bootstrap):
        async with self._lock(node.id):
            node = self.ctx.store.nodes.get(node.id) or node
            row = self.ctx.store.db.execute("SELECT value FROM meta WHERE key=?",
                                            (f"pi_latest_ref:{node.id}",)).fetchone()
            old = node.session_ref or (row[0] if row else None)
            spec = self._spec(node, bootstrap)
            if old:
                status = await self.status(old)
                if old == spec["ref"] and status != "missing":
                    return old
                if status == "busy":
                    raise AgentError("unavailable", "Pi 会话忙碌，空闲后更新会话配置", True)
                return await self._rebuild(node.model_copy(update={"session_ref": old}), bootstrap)
            # Pre-fingerprint sessions used this token-derived reference, even if Core lost its pointer.
            legacy = "pi_" + hashlib.sha256(f"{node.id}:{spec['node_token']}".encode()).hexdigest()[:32]
            status = await self.status(legacy)
            if status == "busy":
                raise AgentError("unavailable", "Pi 会话忙碌，空闲后更新会话配置", True)
            if status != "missing":
                return await self._rebuild(node.model_copy(update={"session_ref": legacy}), bootstrap)
            return await self._ensure(spec)

    def _spec(self, node, bootstrap):
        ctx = self.ctx
        cfg = ctx.config.current.runtime
        model = cfg.models.get(node.kind)
        if not model or not all(model.partition("/")[::2]):
            raise AgentError("invalid_request", "Pi 节点需要配置 provider/model")
        token = ctx.tools.node_token(node.id)
        fresh = bootstrap.model_copy(update={"node": node.model_copy(update={"session_ref": None, "seen_labels": []})})
        tools = [
            {"name": name, "description": TOOL_NOTES[name],
             "parameters": model_input(name, TOOL_MODELS[name][0], node, narrow_chat_target=True)}
            for name in TOOLS_BY_KIND[node.kind]
        ]
        acp_provider = next((provider for provider in cfg.acp_providers
                             if provider.prefix == model.partition("/")[0]), None)
        fingerprint = hashlib.sha256(json.dumps({
            **({"acp_provider": acp_provider.model_dump()} if acp_provider else {}),
            "model": model, "instructions": fresh.instructions, "guides": fresh.guides,
            "tools": tools, "max_steps": cfg.pi_max_steps_per_delivery,
        }, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
        ref = "pi_" + hashlib.sha256(f"{node.id}:{token}:{fingerprint}".encode()).hexdigest()[:32]
        return {
            "mode": "node", "ref": ref, "node_id": node.id, "node_kind": node.kind,
            "model": model, "core_endpoint": f"http://127.0.0.1:{cfg.port}",
            "node_token": token, "bootstrap": fresh.model_dump(mode="json"),
            "tools": tools, "max_steps": cfg.pi_max_steps_per_delivery, "bootstrap_fingerprint": fingerprint,
        }

    async def _ensure(self, spec):
        ref = spec["ref"]
        value = await self.client.request("POST", "/v1/sessions", json_body=spec)
        if value != {"session_ref": ref}:
            raise unavailable()
        self.ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (f"pi_latest_ref:{spec['node_id']}", ref))
        return ref

    async def warm(self, ref):
        """Ask the Host to load the session and report which underlying conversation holds the model's memory."""
        data = await self.client.request("POST", self._path(ref, "warm"), allow_missing=True, timeout=60)
        if data is None:
            return None
        generation = data.get("generation")
        if not isinstance(generation, int) or isinstance(generation, bool) or generation < 0:
            raise unavailable()
        # The next submit to this ref carries the generation its context was built for.
        self.generations[ref] = generation
        return generation

    async def submit(self, ref, delivery):
        data = {"delivery": delivery.model_dump(mode="json")}
        if (generation := self.generations.get(ref)) is not None:
            data["generation"] = generation
        if any(is_voice_turn(event) for event in delivery.events):
            data["thinking_level"] = "low"
        sends = self.ctx.store.sends.list(dlv_id=delivery.id, limit=None)
        if sends:
            previous = [{"snd_id": send.id, "status": send.status,
                         "text": "".join(part.text or "" for part in send.content if part.type == "text")[:200]}
                        for send in sends]
            data["recovery_note"] = ("这次派送此前已经提出以下发送申请，请核对结果并避免重复发送。\n"
                                     + json.dumps(previous, ensure_ascii=False) + "\n\n")
        if await self.client.request("POST", self._path(ref, "deliveries"), json_body=data) != {"accepted": True}:
            raise unavailable()

    async def has_delivery(self, ref, dlv_id):
        data = await self.client.request("GET", self._path(ref, f"deliveries/{quote(dlv_id, safe='')}"),
                                         allow_missing=True)
        status = data.get("status") if data is not None else "absent"
        if status not in ("absent", "running", "finished", "interrupted"):
            raise unavailable()
        return status

    async def events(self, ref, after_seq):
        while True:
            data = await self.client.request("GET", self._path(ref, f"events?after_seq={after_seq}"), allow_missing=True)
            if data is None:
                return
            rows = data.get("events")
            if not isinstance(rows, list) or len(rows) > PAGE_SIZE:
                raise unavailable()
            for row in rows:
                if not isinstance(row, dict):
                    raise unavailable()
                if row.get("type") == "assistant_text":
                    row = {**row, "type": "text"}
                try:
                    event = SessionEvent.model_validate(row)
                except ValidationError:
                    raise unavailable() from None
                if event.session_ref != ref or event.seq != after_seq + 1:
                    raise unavailable()
                after_seq = event.seq
                yield event
            if len(rows) < PAGE_SIZE:
                return

    async def status_detail(self, ref, *, health=False):
        if not REF.fullmatch(ref):
            return {"status": "missing", "context_usage": None}
        data = await self.client.request("GET", self._path(ref, "status"), allow_missing=True,
                                         timeout=.5 if health else None, health=health)
        status = data.get("status") if data is not None else "missing"
        if status not in ("missing", "idle", "busy", "asleep"):
            raise unavailable()
        usage = data.get("context_usage") if isinstance(data, dict) else None
        idle_ms = data.get("idle_ms") if isinstance(data, dict) else None
        if not isinstance(idle_ms, (int, float)) or isinstance(idle_ms, bool) or idle_ms < 0:
            idle_ms = None
        return {"status": status, "context_usage": usage if isinstance(usage, dict) else None, "idle_ms": idle_ms}

    async def status(self, ref, *, health=False):
        return (await self.status_detail(ref, health=health))["status"]

    async def rebuild(self, node, bootstrap):
        async with self._lock(node.id):
            return await self._rebuild(node, bootstrap)

    async def _rebuild(self, node, bootstrap):
        ctx = self.ctx
        current = ctx.store.nodes.require(node.id)
        if current.session_ref and current.session_ref != node.session_ref:
            if await self.status(current.session_ref) != "missing":
                return current.session_ref
        old = node.session_ref
        marker = f"pi_rebuild:{node.id}"
        previous = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (marker,)).fetchone()
        if previous != (json.dumps(old),):
            with ctx.store.transaction():
                ctx.tools.revoke_node_token(node.id)
                ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (marker, json.dumps(old)))
        if old and REF.fullmatch(old):
            data = await self.client.request("POST", self._path(old, "retire"), allow_missing=True)
            if data is not None and data != {"retired": True}:
                raise unavailable()
        return await self._ensure(self._spec(node, bootstrap))

    async def cancel(self, ref, dlv_id):
        data = await self.client.request("POST", self._path(ref, "cancel"),
            json_body={"dlv_id": dlv_id}, allow_missing=True)
        status = data.get("status") if data is not None else "not_running"
        if status not in ("cancelled", "not_running", "unsupported"):
            raise unavailable()
        return status

    def set_mode(self, mode):
        raise AgentError("forbidden", "Pi 调试控制只可由测试假底座提供")
