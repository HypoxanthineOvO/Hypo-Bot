"""通信总机的 stdio MCP 转发层。"""
import argparse
from collections.abc import Callable
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from ..brand import APP_NAME
from .client import CommsClient
from .models import CommsAskRequest, InquiryStatus, MemoryKind


def create_server(client_factory: Callable[[], CommsClient] = CommsClient):
    mcp = FastMCP("hypo-agent-comms")

    @mcp.tool()
    async def comms_ask(request: CommsAskRequest) -> dict[str, Any]:
        """向人、主人或 Super Agent（to='agent'）提出问题，或发送一条通知。"""
        return await client_factory().ask(request.model_dump(mode="json"))

    @mcp.tool()
    async def comms_wait(inquiry_id: str, timeout_s: Annotated[float, Field(ge=0, le=300)] = 30) -> dict[str, Any]:
        """长轮询一次，返回挂单最新状态。"""
        return await client_factory().wait(inquiry_id, timeout_s)

    @mcp.tool()
    async def comms_status(inquiry_id: str) -> dict[str, Any]:
        """查询挂单。"""
        return await client_factory().status(inquiry_id)

    @mcp.tool()
    async def comms_cancel(inquiry_id: str, reason: str | None = None) -> dict[str, Any]:
        """取消等待答复的挂单。"""
        return await client_factory().cancel(inquiry_id, reason)

    @mcp.tool()
    async def comms_list(status: InquiryStatus | None = None, session_id: str | None = None,
                         place_key: str | None = None, limit: Annotated[int, Field(ge=1, le=200)] = 50,
                         offset: Annotated[int, Field(ge=0)] = 0) -> dict[str, Any]:
        """按状态、原会话或场所列出挂单。"""
        return await client_factory().list(status=status, session_id=session_id, place_key=place_key,
                                           limit=limit, offset=offset)

    @mcp.tool()
    async def memory_search(query: str = "", kinds: list[MemoryKind] | None = None,
                            limit: Annotated[int, Field(ge=1, le=100)] = 20) -> dict[str, Any]:
        """只读检索全局记忆（档案对象、人物、偏好规则、原话、群知识、主人状态、问题单，已屏蔽财务/私密条目）。"""
        return await client_factory().memory_search(query=query, kinds=kinds, limit=limit)

    @mcp.tool()
    async def memory_read(kind: MemoryKind, item_id: str) -> dict[str, Any]:
        """按类别和编号只读查看一条全局记忆详情。"""
        return await client_factory().memory_read(kind, item_id)

    return mcp


def main():
    parser = argparse.ArgumentParser(description=f"{APP_NAME} 通信总机 MCP")
    parser.add_argument("--url")
    parser.add_argument("--config-dir")
    args = parser.parse_args()
    create_server(lambda: CommsClient(url=args.url, config_dir=args.config_dir)).run(transport="stdio")


if __name__ == "__main__":
    main()
