import hashlib

from hypo_agent.schema import AgentError
from starlette.responses import JSONResponse


class SessionAuth:
    def __init__(self, app, identify):
        self.app, self.identify = app, identify
        self.owners = {}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers", []))
        try:
            authorization = headers.get(b"authorization", b"")
            node_id = self.identify(authorization.decode())
            owner = (node_id, hashlib.sha256(authorization).digest())
            session_id = headers.get(b"mcp-session-id", b"").decode()
            if session_id in self.owners and self.owners[session_id] != owner:
                raise AgentError("forbidden", "这个工具会话不属于该节点")
        except AgentError as exc:
            response = JSONResponse(exc.error.model_dump(exclude_none=True),
                                    status_code=401 if exc.error.code == "unauthorized" else 403)
            return await response(scope, receive, send)

        async def authenticated_send(message):
            if message["type"] == "http.response.start":
                session = dict(message.get("headers", [])).get(b"mcp-session-id")
                if session:
                    self.owners.setdefault(session.decode(), owner)
            await send(message)
        await self.app(scope, receive, authenticated_send)
