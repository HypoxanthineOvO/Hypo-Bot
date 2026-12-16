"""让 MCP 客户端的所有生命周期在同一个任务里进入和退出。"""
import asyncio
import httpx
from fastapi import FastAPI
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


class MCPConnection:
    def __init__(self, ctx, node_id=None):
        self.ctx, self.node_id = ctx, node_id or ctx.nodes.director().id
        self.closed = asyncio.Event()

    async def start(self):
        self.ready = asyncio.get_running_loop().create_future()
        self.task = asyncio.create_task(self.run())
        def ended(task):
            if not self.ready.done():
                self.ready.set_exception(task.exception() or RuntimeError("工具会话未能启动"))
        self.task.add_done_callback(ended)
        return await self.ready

    async def run(self):
        app = FastAPI()
        self.ctx.tools.register(app)
        await self.ctx.tools.start()
        try:
            headers = {"Authorization": "Bearer " + self.ctx.tools.node_token(self.node_id),
                       "Accept": "application/json, text/event-stream"}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), headers=headers) as http:
                async with streamable_http_client("http://127.0.0.1:1/mcp/", http_client=http) as (read, write, session):
                    async with ClientSession(read, write) as client:
                        initialized = await client.initialize()
                        self.ready.set_result((client, http, session, initialized.protocolVersion))
                        await self.closed.wait()
        finally:
            await self.ctx.tools.stop()

    async def stop(self):
        self.closed.set()
        await self.task
