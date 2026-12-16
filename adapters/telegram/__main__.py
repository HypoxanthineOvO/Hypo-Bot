import argparse
import logging

import uvicorn

from hypo_agent.logging_setup import redact_log_text
from . import create_app
from .client import redact


class AdapterFormatter(logging.Formatter):
    def formatException(self, exc_info):
        # HTTP exceptions can embed credential-bearing URLs and request bodies.
        return exc_info[0].__name__

    def format(self, record):
        return " ".join(redact_log_text(redact(super().format(record))).splitlines())


def configure_logging():
    handler = logging.StreamHandler()
    handler.setFormatter(AdapterFormatter("%(asctime)s %(levelname)s %(name)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    logging.basicConfig(handlers=[handler], level=logging.WARNING, force=True)
    logging.getLogger("adapters.telegram").setLevel(logging.INFO)


def main():
    parser = argparse.ArgumentParser(description="启动 Hypo-Agent Telegram 适配器")
    parser.add_argument("--config-dir", default="config")
    parser.add_argument("--telegram-config", default="config/telegram.yaml")
    parser.add_argument("--data-dir", default="data/telegram")
    parser.add_argument("--core-url", default="http://127.0.0.1:18420")
    parser.add_argument("--host", choices=("127.0.0.1",), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18425)
    args = parser.parse_args()
    configure_logging()
    app = create_app(args.config_dir, args.data_dir, args.core_url, args.telegram_config)
    uvicorn.run(app, host=args.host, port=args.port, access_log=False, log_config=None, log_level="warning")


if __name__ == "__main__":
    main()
