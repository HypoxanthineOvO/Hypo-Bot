import json
import secrets
from fastapi import APIRouter, Request
from mcp.server.fastmcp import FastMCP
from mcp.server.lowlevel.server import request_ctx
from mcp.types import Tool, CallToolResult, ImageContent, TextContent
from hypo_agent.brand import APP_NAME
from hypo_agent.nodes.tool_notes import TOOL_NOTES
from hypo_agent.schema import TOOL_MODELS, ToolInvocation, AgentError
from .mcp_schema import model_input

IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})


def format_mcp_tool_result(result):
    if not isinstance(result, dict):
        return result
    item = result.get("item")
    data = item.get("data") if isinstance(item, dict) else None
    image = data.get("image") if isinstance(data, dict) else result.get("image")
    if not (isinstance(image, dict) and isinstance(b64 := image.get("data"), str) and b64
            and isinstance(mime := image.get("mime_type"), str) and mime in IMAGE_MIMES):
        return result
    marker = {"mime_type": mime, "attached_as_image_block": True}
    sanitized = dict(result)
    if isinstance(data, dict) and "image" in data:
        sanitized["item"] = {**item, "data": {**data, "image": marker}}
    if "image" in sanitized and isinstance(sanitized["image"], dict):
        sanitized["image"] = marker
    return CallToolResult(
        structuredContent=sanitized,
        content=[
            TextContent(type="text", text=json.dumps(sanitized, ensure_ascii=False)),
            ImageContent(type="image", data=b64, mimeType=mime),
        ],
    )


def node_token(self, node_id):
    self.ctx.store.nodes.require(node_id)
    key = f"node_token:{node_id}"
    row = self.ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    if row:
        return row[0]
    token = secrets.token_urlsafe(32)
    self.ctx.store.db.execute("INSERT INTO meta VALUES(?,?)", (key, token))
    return token


def revoke_node_token(self, node_id):
    self.ctx.store.db.execute("DELETE FROM meta WHERE key=?", (f"node_token:{node_id}",))


def identify(self, header):
    if not header.startswith("Bearer "):
        raise AgentError("unauthorized", "需要会话令牌")
    row = self.ctx.store.db.execute("SELECT key FROM meta WHERE value=? AND key GLOB 'node_token:*'",
                                    (header[7:],)).fetchone()
    if not row:
        raise AgentError("unauthorized", "会话令牌不正确")
    return row[0].split(":", 1)[1]


def identify_mcp(self, header):
    return self.identify(header)


def register(self, app):
    router = APIRouter()

    @router.post("/v1/tools/call", response_model=dict)
    async def call(body: ToolInvocation, request: Request):
        return await self.invoke(self.identify(request.headers.get("authorization", "")), body)

    app.include_router(router)
    self.mcp = FastMCP(f"{APP_NAME} tools", stateless_http=False, json_response=True,
                       streamable_http_path="/")
    server = self.mcp._mcp_server

    @server.list_tools()
    async def list_tools():
        runtime = self.ctx.config.current.runtime
        def input_schema(name, args):
            if runtime.backend != "pi":
                return args.model_json_schema()
            return model_input(name, args, None, narrow_chat_target=True)

        return [Tool(name=name, description=TOOL_NOTES[name] if name == "outbox.send" else self.description(name),
                     inputSchema=input_schema(name, args),
                     outputSchema=result.model_json_schema())
                for name, (args, result) in TOOL_MODELS.items()]

    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        try:
            context = request_ctx.get()
            node_id = self.identify(context.request.headers.get("authorization", ""))
            invocation = bind_request(self, context, node_id, name, arguments)
            return format_mcp_tool_result(await self.invoke(node_id, invocation))
        except AgentError as exc:
            error = exc.error.model_dump(exclude_none=True)
            return CallToolResult(isError=True, structuredContent=error,
                content=[TextContent(type="text", text=json.dumps(error, ensure_ascii=False))])

    from .auth import SessionAuth
    app.mount("/mcp", SessionAuth(self.mcp.streamable_http_app(), self.identify_mcp))


def bind_request(self, context, node_id, name, arguments):
    meta = context.meta.model_dump() if context.meta else {}
    session_id = context.request.headers.get("mcp-session-id")
    if not session_id:
        raise AgentError("invalid_request", "需要先初始化工具会话")
    key = f"mcp_request:{session_id}:{json.dumps(context.request_id)}"
    row = self.ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    if row:
        binding = json.loads(row[0])
        if binding["node_id"] != node_id:
            raise AgentError("forbidden", "这个工具会话不属于该节点")
        for field in ("dlv_id", "tool_call_id"):
            if meta.get(field) is not None and meta[field] != binding[field]:
                raise AgentError("duplicate", "重复请求与先前绑定的派送不一致")
    else:
        dlv_id = meta.get("dlv_id")
        if not dlv_id:
            active = self.ctx.store.deliveries.list(node_id=node_id, status="submitted", limit=2)
            if len(active) != 1:
                raise AgentError("forbidden", "这个节点没有唯一正在处理的派送")
            dlv_id = active[0].id
        tool_id = meta.get("tool_call_id") or f"mcp:{session_id}:{json.dumps(context.request_id)}"
        if not isinstance(dlv_id, str) or not isinstance(tool_id, str):
            raise AgentError("invalid_request", "派送编号和工具调用编号必须是文字")
        binding = {"node_id": node_id, "dlv_id": dlv_id, "tool_call_id": tool_id}
        self.ctx.store.db.execute("INSERT INTO meta VALUES(?,?)", (key, json.dumps(binding)))
    return ToolInvocation(dlv_id=binding["dlv_id"], tool_call_id=binding["tool_call_id"],
                          name=name, arguments=arguments)


async def start(self):
    if self.mcp:
        self.mcp_lifespan = self.mcp.session_manager.run()
        await self.mcp_lifespan.__aenter__()


async def stop(self):
    if self.mcp_lifespan:
        await self.mcp_lifespan.__aexit__(None, None, None)
