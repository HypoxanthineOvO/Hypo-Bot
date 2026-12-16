"""CLI 与 MCP 共用的本机 HTTP 客户端。"""
import os
from pathlib import Path

import httpx
import yaml

from .store import safe

DEFAULT_URL = "http://127.0.0.1:18420"


class CommsClientError(Exception):
    pass


class CommsClient:
    def __init__(self, *, url=None, config_dir=None, transport=None):
        explicit_url = url or os.getenv("HYPO_COMMS_URL")
        resolved_dir = config_dir or os.getenv("HYPO_COMMS_CONFIG_DIR") or os.getenv("HYPO_AGENT_CONFIG_DIR")
        self.url = (explicit_url or DEFAULT_URL).rstrip("/")
        self.token = os.getenv("HYPO_COMMS_TOKEN")
        runtime = None
        if resolved_dir is not None and (not self.token or not explicit_url):
            try:
                runtime = yaml.safe_load((Path(resolved_dir) / "runtime.yaml").read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError, yaml.YAMLError):
                if not self.token:
                    raise CommsClientError("无法从 runtime.yaml 读取 console_token") from None
        if not self.token and runtime is not None:
            try:
                self.token = runtime["console_token"]
            except (KeyError, TypeError):
                raise CommsClientError("无法从 runtime.yaml 读取 console_token") from None
        if not explicit_url and isinstance(runtime, dict) and runtime.get("port"):
            host = runtime.get("host") or "127.0.0.1"
            if host == "0.0.0.0":
                host = "127.0.0.1"
            self.url = f"http://{host}:{runtime['port']}"
        if not isinstance(self.token, str) or not self.token:
            raise CommsClientError("请设置 HYPO_COMMS_TOKEN 或传入 --config-dir")
        self.transport = transport

    async def request(self, method, path, *, body=None, params=None, timeout=15):
        try:
            async with httpx.AsyncClient(base_url=self.url, trust_env=False, transport=self.transport,
                                         timeout=timeout, headers={"Authorization": f"Bearer {self.token}"}) as client:
                response = await client.request(method, "/v1/comms" + path, json=body, params=params)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            raise CommsClientError("通信总机连接失败或超时") from None
        try:
            result = response.json()
        except ValueError:
            raise CommsClientError(f"通信总机返回无法识别的响应（HTTP {response.status_code}）") from None
        if not response.is_success:
            message = result.get("message", "") if isinstance(result, dict) else ""
            raise CommsClientError(f"HTTP {response.status_code} {safe(message).replace(self.token, '[已隐藏密钥]')}".strip())
        return result

    @staticmethod
    def inquiry_path(inquiry_id):
        if not inquiry_id.startswith("inq_") or not inquiry_id.removeprefix("inq_").isalnum():
            raise CommsClientError("挂单编号格式不正确")
        return f"/inquiries/{inquiry_id}"

    async def ask(self, body):
        return await self.request("POST", "/ask", body=body)

    async def wait(self, inquiry_id, timeout_s=30):
        return await self.request("GET", self.inquiry_path(inquiry_id) + "/wait",
                                  params={"timeout_s": timeout_s}, timeout=timeout_s + 10)

    async def status(self, inquiry_id):
        return await self.request("GET", self.inquiry_path(inquiry_id))

    async def cancel(self, inquiry_id, reason=None):
        return await self.request("POST", self.inquiry_path(inquiry_id) + "/cancel", body={"reason": reason})

    async def list(self, **filters):
        return await self.request("GET", "/inquiries",
                                  params={key: value for key, value in filters.items() if value is not None})

    async def direct_notice(self, body):
        return await self.request("POST", "/direct_send_notice", body=body)

    async def memory_search(self, *, query="", kinds=None, limit=20):
        params = {"q": query, "limit": limit}
        if kinds:
            params["kinds"] = ",".join(kinds) if isinstance(kinds, (list, tuple)) else kinds
        return await self.request("GET", "/memory/search", params=params)

    async def memory_read(self, kind, item_id):
        if not kind or "/" in kind or not item_id or "/" in item_id:
            raise CommsClientError("记忆类别或编号格式不正确")
        return await self.request("GET", f"/memory/{kind}/{item_id}")
