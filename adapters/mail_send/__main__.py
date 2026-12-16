import argparse
import json
from pathlib import Path

from . import verify_account
from hypo_agent.proactive.works_client.config import load


def main():
    parser = argparse.ArgumentParser(description="只检查 SMTP 连接、TLS 和可选认证，不发信")
    parser.add_argument("--verify", required=True, metavar="ACCOUNT")
    parser.add_argument("--auth", action="store_true")
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()
    config = load(args.config).mail_send if args.config else None
    if args.config and not config:
        parser.error("未配置 mail_send")
    report = verify_account(args.verify, auth=args.auth, config=config)
    print(json.dumps(report))
    return int(not report["ok"])


if __name__ == "__main__":
    raise SystemExit(main())
