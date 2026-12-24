"""CLI entrypoint for the generic Hypo-Channel v1 adapter."""
from __future__ import annotations

import argparse
import asyncio

import uvicorn

from . import create_app


def main() -> None:
    parser = argparse.ArgumentParser(description="启动通用 Hypo-Channel v1 适配器")
    parser.add_argument("--config-dir", default="config", help="含 channels.yaml 的目录")
    parser.add_argument("--channel-config", default="config/channel.yaml")
    parser.add_argument("--data-dir", default="data/channel")
    parser.add_argument("--core-url", default="http://127.0.0.1:18420")
    parser.add_argument("--port", type=int, default=18428)
    parser.add_argument("--reset-cursor", action="store_true", help="清除游标后退出")
    args = parser.parse_args()
    app = create_app(args.config_dir, args.data_dir, args.core_url, args.channel_config)
    if args.reset_cursor:
        adapter = app.state.adapter
        adapter.reset_cursor()
        asyncio.run(adapter.aclose())
        adapter.store.close()
        print("读取游标已清除")
        return
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False, log_level="warning")


if __name__ == "__main__":
    main()
