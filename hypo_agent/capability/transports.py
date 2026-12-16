"""通用传输适配层，不包含真实业务的地址或凭据。"""
import json
import os
import re
import stat
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

import httpx
from hypo_agent.schema import AgentError

_CAPABILITY_READ_TIMEOUTS = {
    "ops.storage.inspect": 40.0,
    "ops.storage.maintain": 270.0,
    # A Works write reads the plan and then submits a PUT. Each adapter timeout can be set up to 60s.
    "works.tasks.upsert": 135.0,
    "works.subtasks.upsert": 135.0,
    "works.events.upsert": 135.0,
    "works.deadlines.upsert": 135.0,
    "works.items.complete": 135.0,
    "works.changes.undo": 135.0,
    "mail.sync": 300.0,
    "mail.search": 300.0,
    "mail.download_attachment": 180.0,
    "mail.send": 120.0,
}


def object_result(value):
    if not isinstance(value, dict):
        raise AgentError("unavailable", "能力服务没有返回对象结果")
    return value


class HttpTransport:
    def __init__(self, http, http_for=None):
        self.http, self.http_for = http, http_for

    def endpoint(self, capability):
        endpoint = capability.transport.endpoint
        if not endpoint or not endpoint.startswith(("http://", "https://")):
            raise AgentError("invalid_request", "HTTP 能力尚未配置服务地址")
        return endpoint.rstrip("/")

    @asynccontextmanager
    async def client(self, capability):
        socket = capability.transport.unix_socket
        if socket is None:
            yield self.http_for(self.endpoint(capability), self.http) if self.http_for else self.http
            return
        path = Path(socket)
        try:
            parent = path.parent.lstat()
            info = path.lstat()
            private = (stat.S_ISDIR(parent.st_mode) and not parent.st_mode & 0o077
                       and stat.S_ISSOCK(info.st_mode) and parent.st_uid == info.st_uid == os.getuid())
        except OSError:
            private = False
        if not private:
            raise AgentError("unavailable", "能力服务的同用户私有套接字不可用")
        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=socket, trust_env=False),
                                    trust_env=False, timeout=20) as client:
            yield client

    async def call(self, capability, cap_id, args):
        async with self.client(capability) as client:
            timeout = _CAPABILITY_READ_TIMEOUTS.get(capability.id)
            options = {}
            if timeout is not None:
                timeouts = client.timeout.as_dict()
                if timeouts["read"] is not None:
                    timeouts["read"] = max(timeout, timeouts["read"])
                options["timeout"] = httpx.Timeout(**timeouts)
            response = await client.post(self.endpoint(capability) + "/call", json={
                "capability_id": capability.id, "cap_id": cap_id, "args": args}, **options)
            if 400 <= response.status_code < 500:
                err_code = None
                candidates = []
                try:
                    body = response.json()
                    if isinstance(body, dict) and isinstance(body.get("error"), str):
                        err_code = body["error"]
                        if (err_code in ("works_similar_match", "works_ambiguous_match")
                                and isinstance(body.get("candidate_ids"), list)):
                            candidates = [item for item in body["candidate_ids"][:5] if isinstance(item, str)
                                          and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", item)]
                except ValueError:
                    pass
                detail = f"（{err_code}）" if err_code else ""
                if response.status_code == 409 and err_code and err_code not in ("running", "unknown"):
                    if candidates:
                        detail += "，候选事项 ID：" + "、".join(candidates)
                    raise AgentError("invalid_request", f"能力请求冲突{detail}")
                if response.status_code in (400, 422):
                    raise AgentError("invalid_request", f"能力参数校验失败{detail}，请对照能力 input_schema 修正 args 后重试")
                if response.status_code == 403:
                    raise AgentError("forbidden", f"能力服务拒绝该请求{detail}")
                if response.status_code == 404:
                    raise AgentError("not_found", f"能力服务未找到目标资源{detail}")
            response.raise_for_status()
            return object_result(response.json())

    async def query(self, capability, cap_id):
        async with self.client(capability) as client:
            response = await client.get(self.endpoint(capability) + "/calls/" + quote(cap_id, safe=""))
            response.raise_for_status()
            return object_result(response.json())


class McpTransport:
    def __init__(self, http, http_for=None):
        self.http, self.http_for = http, http_for

    async def invoke(self, capability, name, arguments):
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client
        endpoint = capability.transport.endpoint
        if not endpoint:
            raise AgentError("invalid_request", "MCP 能力尚未配置服务地址")
        http = self.http_for(endpoint, self.http) if self.http_for else self.http
        async with streamable_http_client(endpoint, http_client=http) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                result = await session.call_tool(name, arguments)
        if result.isError:
            raise AgentError("unavailable", "MCP 能力服务报告执行失败")
        if result.structuredContent is not None:
            return object_result(result.structuredContent)
        text = "".join(block.text for block in result.content if block.type == "text")
        return object_result(json.loads(text))

    async def call(self, capability, cap_id, args):
        return await self.invoke(capability, capability.id, {"cap_id": cap_id, "args": args})

    async def query(self, capability, cap_id):
        return await self.invoke(capability, capability.id + ".status", {"cap_id": cap_id})


def status_result(value):
    value = object_result(value)
    state = value.get("state")
    if state not in ("ok", "failed", "running", "unknown", "not_seen"):
        raise AgentError("unavailable", "能力服务没有给出可确认的执行状态")
    if state == "ok":
        object_result(value.get("result"))
    return value


def transport_for(service, capability):
    return service.transports[capability.transport.type]
