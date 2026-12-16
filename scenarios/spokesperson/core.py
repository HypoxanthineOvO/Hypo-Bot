"""Comparison-only core: leave downstream handoffs queued, without running more models."""
import argparse

import uvicorn

from hypo_agent.core import create_app
from hypo_agent.core.server import CoreServer
from . import CHAT


def fence_downstream(ctx):
    execute = ctx.runtime._worker

    async def first_node_only(node_id):
        if node_id == CHAT:
            await execute(node_id)

    ctx.runtime._worker = first_node_only


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config-dir', required=True)
    parser.add_argument('--data-dir', required=True)
    parser.add_argument('--port', type=int, required=True)
    args = parser.parse_args()
    app = create_app(args.config_dir, args.data_dir)
    ctx = app.state.ctx
    if not ctx.config.current.runtime.test_hooks:
        parser.error('仅启用测试接口的演习配置可用')
    fence_downstream(ctx)
    config = uvicorn.Config(app, host='127.0.0.1', port=args.port, timeout_graceful_shutdown=2)
    CoreServer(config, ctx.shutdown_requested).run()


if __name__ == '__main__':
    main()
