"""Model invocations shared by proactive jobs."""
import asyncio
from contextlib import nullcontext
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re

import httpx

from hypo_agent.gate.secrets import redact_secrets
from hypo_agent.config.models import LlmProviderConfig
from hypo_agent.runtime.worker.drivers import _terminate_proc

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class LlmResponse:
    text: str
    model: str
    provider: str


class LlmError(RuntimeError):
    def __init__(self, code, *, provider=None, model=None, status=None, stage="model", stderr=None):
        super().__init__(f"{code}: {stderr}" if stderr else code)
        self.code, self.provider, self.model = code, provider, model
        self.status, self.stage, self.stderr = status, stage, stderr


def failure_detail(exc, stage):
    if isinstance(exc, LlmError):
        return {key: redact_secrets(value) if isinstance(value, str) else value
                for key, value in dict(stage=exc.stage, provider=exc.provider, model=exc.model,
                http_status=exc.status, code=exc.code, stderr=exc.stderr).items() if value is not None}
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return dict(stage=stage, code="auth_failed" if status in (401, 403) else "http_error", http_status=status)
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return dict(stage=stage, code="model_timeout" if stage == "model" else "timeout")
    if isinstance(exc, httpx.TransportError):
        return dict(stage=stage, code="network_error")
    msg = str(exc).strip()
    if msg and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", msg):
        return dict(stage=stage, code=msg)
    return dict(stage=stage, code=type(exc).__name__)


THINK = re.compile(r"<think\b[^>]*>.*?</think\s*>", re.I | re.S)
SSH_VARS = ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")


def json_objects(text):
    text = THINK.sub("", text)
    decoder = json.JSONDecoder()
    candidates = re.findall(r"```(?:json)?\s*(.*?)```", text, re.I | re.S)
    for candidate in (*candidates, text):
        try:
            value = json.loads(candidate)
        except ValueError:
            for match in re.finditer(r"\{", candidate):
                try:
                    value, _ = decoder.raw_decode(candidate, match.start())
                except ValueError:
                    continue
                if isinstance(value, dict):
                    yield value
        else:
            if isinstance(value, dict):
                yield value


def extract_json_object(text: str) -> dict:
    for value in json_objects(text):
        return value
    raise LlmError("model_json_object_missing")


async def openai(provider, model, system, user, json_mode, transport):
    if not provider.base_url:
        raise LlmError("model_base_url_missing")
    key = os.environ.get(provider.api_key_env or "")
    if not key and provider.api_key_file:
        try:
            key = Path(provider.api_key_file).expanduser().read_text().strip()
        except (OSError, UnicodeError):
            raise LlmError("model_api_key_unavailable") from None
    if (provider.api_key_env or provider.api_key_file) and not key:
        raise LlmError("model_api_key_unavailable")
    body = {"model": model, "messages": [{"role": "system", "content": system},
                                        {"role": "user", "content": user}]}
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    async with httpx.AsyncClient(trust_env=False, proxy=provider.proxy_url, timeout=provider.timeout_s,
                                 transport=transport, follow_redirects=False) as http:
        response = await http.post(provider.base_url.rstrip("/") + "/chat/completions", json=body, headers=headers)
        if response.is_error:
            raise LlmError("auth_failed" if response.status_code in (401, 403) else "model_http_error",
                           status=response.status_code)
        return response.json()["choices"][0]["message"]["content"]


async def command_text(args, env):
    proc = await asyncio.create_subprocess_exec(*args, env=env, start_new_session=True, stdout=asyncio.subprocess.PIPE,
                                               stderr=asyncio.subprocess.PIPE)
    completed = False
    try:
        stdout, stderr = await proc.communicate()
        completed = True
        if proc.returncode:
            # Redact before truncation so the tail cannot start inside a credential.
            raw = redact_secrets(stderr.decode("utf-8", errors="replace"))
            hints = [line.strip() for line in raw.splitlines()
                     if any(tok in line for tok in ("providerCode", "responseStatus", "INVALID_API_KEY", "401", "403", "Error:"))]
            prefix = " | ".join(dict.fromkeys(hints[:4]))
            tail = raw.encode()[-2048:].decode("utf-8", errors="ignore").strip()
            summary = f"{prefix}\n{tail}" if prefix and prefix not in tail else tail
            code = ("auth_failed" if any(tok in raw for tok in ("INVALID_API_KEY", "responseStatus: 401", "responseStatus: 403", "status: 401", "status: 403"))
                    else "model_command_failed")
            log.warning("Model command exited with code %s (%s)%s", proc.returncode, code, f": {summary}" if summary else "")
            raise LlmError(code, stderr=summary or None)
        return stdout.decode()
    finally:
        await _terminate_proc(proc, force_group=not completed)


def opencode_text(stdout):
    chunks = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "error":
            raise LlmError("model_command_failed")
        if event.get("type") == "text":
            chunks.append(event["part"]["text"])
    return "".join(chunks)


async def acp_text(binary, env, model, prompt):
    proc = await asyncio.create_subprocess_exec(binary, "acp", env=env, start_new_session=True,
                                               stdin=asyncio.subprocess.PIPE,
                                               stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    chunks = []

    async def rpc(request_id, method, params):
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method,
                                     "params": params}, ensure_ascii=False) + "\n").encode())
        await proc.stdin.drain()
        while raw := await proc.stdout.readline():
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if msg.get("id") == request_id and "method" not in msg:
                if "error" in msg:
                    raise LlmError(f"model_acp_{method}_failed")
                return msg.get("result")
            if msg.get("method") == "session/update":
                update = msg.get("params", {}).get("update", {})
                if update.get("sessionUpdate") == "agent_message_chunk":
                    content = update.get("content", {})
                    if content.get("type") == "text":
                        chunks.append(content["text"])
            elif "id" in msg and "method" in msg:
                proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": msg["id"],
                                              "error": {"code": -32601, "message": "Method not found"}}) + "\n").encode())
                await proc.stdin.drain()
        raise LlmError("model_acp_disconnected")

    completed = False
    try:
        await rpc(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {},
                                    "clientInfo": {"name": "hypo-agent-proactive", "version": "1"}})
        session = await rpc(2, "session/new", {"cwd": os.getcwd(), "mcpServers": []})
        sid = session["sessionId"]
        await rpc(3, "session/set_model", {"sessionId": sid, "modelId": model})
        await rpc(4, "session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": prompt}]})
        completed = True
        return "".join(chunks)
    finally:
        proc.stdin.close()
        await _terminate_proc(proc, force_group=not completed)


async def invoke_model(model_spec: str, providers: dict[str, LlmProviderConfig], system_prompt: str,
                       user_prompt: str, *, json_mode: bool = False, http_transport=None,
                       default_timeout_s: float | None = None, allow_no_timeout: bool = False) -> LlmResponse:
    provider_id, _, model = model_spec.partition("/")
    if not provider_id or not model or provider_id not in providers:
        raise LlmError("model_provider_or_id_missing", provider=provider_id, model=model)
    provider = providers[provider_id]
    prompt = system_prompt + "\n\n" + user_prompt
    timeout_s = provider.timeout_s
    if "timeout_s" not in provider.model_fields_set and (default_timeout_s is not None or allow_no_timeout):
        timeout_s = default_timeout_s
    try:
        async with asyncio.timeout(timeout_s) if timeout_s is not None else nullcontext():
            if provider.kind == "openai_compat":
                text = await openai(provider, model, system_prompt, user_prompt, json_mode, http_transport)
            else:
                env = {**os.environ, **provider.extra_env}
                if provider.kind == "zcode_cli":
                    if provider.provider_config_file:
                        env["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"] = str(Path(provider.provider_config_file).expanduser())
                    stdout = await command_text([provider.binary or "zcode", "--model", model, "--mode", "yolo",
                                                  "--json", "--prompt", prompt], env)
                    text = next((value["response"] for value in json_objects(stdout) if "response" in value), None)
                elif provider.kind == "opencode_cli":
                    stdout = await command_text([provider.binary or "opencode", "run", "-m", model, "--format",
                                                  "json", prompt], env)
                    text = opencode_text(stdout)
                else:
                    for name in SSH_VARS:
                        env.pop(name, None)
                    text = await acp_text(provider.binary or "agy", env, model, prompt)
            if not isinstance(text, str):
                raise LlmError("model_invalid_response")
            text = (THINK.sub("", text) if provider.strip_think_tags else text).strip()
            if not text:
                raise LlmError("model_empty_response")
            return LlmResponse(text, model, provider_id)
    except LlmError as exc:
        exc.provider, exc.model = provider_id, model
        raise
    except (TimeoutError, httpx.TimeoutException):
        raise LlmError("model_timeout", provider=provider_id, model=model) from None
    except httpx.TransportError:
        raise LlmError("network_error", provider=provider_id, model=model) from None
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, httpx.HTTPError):
        raise LlmError("model_transport_or_response_error", provider=provider_id, model=model) from None
