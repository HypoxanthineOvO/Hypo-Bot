"""先通知长连接收尾，再让 Uvicorn 等待连接和执行 lifespan 清理。"""
import signal
import uvicorn


class CoreServer(uvicorn.Server):
    def __init__(self, config, shutdown_requested):
        super().__init__(config)
        self.shutdown_requested = shutdown_requested

    def handle_exit(self, sig, frame):
        self.shutdown_requested.set()
        # 信号已作为正常停机处理，不让 Uvicorn 在清理后重发并以信号码退出。
        if self.should_exit and sig == signal.SIGINT:
            self.force_exit = True
        self.should_exit = True

    async def shutdown(self, sockets=None):
        # 也覆盖程序设置 should_exit，而不是从信号发起的停机。
        self.shutdown_requested.set()
        await super().shutdown(sockets=sockets)
