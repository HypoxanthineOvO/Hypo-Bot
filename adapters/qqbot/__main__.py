"""Start the adapter as a single local process."""
import argparse

import uvicorn

from . import create_app


def main():
    parser = argparse.ArgumentParser(description="启动 Hypo-Agent 官方 QQ Bot 适配器")
    parser.add_argument("--config-dir", default="config")
    parser.add_argument("--qqbot-config")
    parser.add_argument("--data-dir", default="data/qqbot")
    parser.add_argument("--files-dir", help="共享附件目录")
    parser.add_argument("--core-url", default="http://127.0.0.1:18420")
    parser.add_argument("--host", choices=("127.0.0.1",), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18436)
    args = parser.parse_args()
    app = create_app(args.config_dir, args.data_dir, args.core_url, args.qqbot_config, files_dir=args.files_dir)
    uvicorn.run(app, host=args.host, port=args.port, access_log=False, log_level="warning")


if __name__ == "__main__":
    main()
