import argparse
import asyncio
import uvicorn
from . import create_app


def main():
    parser = argparse.ArgumentParser(description="启动 Hypo-WeChat 微信适配器（只收不发）")
    parser.add_argument("--config-dir", default="config", help="含 channels.yaml 的目录")
    parser.add_argument("--wechat-config", default="config/wechat.yaml")
    parser.add_argument("--data-dir", default="data/wechat")
    parser.add_argument("--core-url", default="http://127.0.0.1:18420")
    parser.add_argument("--port", type=int, default=18423)
    parser.add_argument("--reset-cursor", action="store_true",
                        help="清掉读取位置后退出；下次启动按 start_from 重新定位（游标失效 gap 时用）")
    args = parser.parse_args()
    app = create_app(args.config_dir, args.data_dir, args.core_url, args.wechat_config)
    if args.reset_cursor:
        adapter = app.state.adapter
        adapter.reset_cursor()
        asyncio.run(adapter.source.aclose())
        adapter.store.close()
        print("读取位置已清除")
        return
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False, log_level="warning")


if __name__ == "__main__":
    main()
