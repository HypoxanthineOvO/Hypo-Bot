import argparse
import uvicorn
from . import create_app


def main():
    parser = argparse.ArgumentParser(description="启动四渠道模拟器")
    parser.add_argument("--config-dir", default="config")
    parser.add_argument("--data-dir", default="data/sim")
    parser.add_argument("--files-dir", help="共享附件目录，默认取数据目录的上一级下的 files")
    parser.add_argument("--core-url", default="http://127.0.0.1:18420")
    parser.add_argument("--port", type=int, default=18421)
    parser.add_argument("--presets", default="adapters/sim/presets.yaml")
    parser.add_argument("--send-delay-s", type=float, default=0, help="场景测试用发送回执延迟")
    args = parser.parse_args()
    app = create_app(args.config_dir, args.data_dir, args.core_url, args.presets, files_dir=args.files_dir)
    app.state.simulator.send_delay_s = args.send_delay_s
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False)


if __name__ == "__main__":
    main()
