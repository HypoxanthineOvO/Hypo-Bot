"""Read-only CLI for querying the local mail archive and syncing IMAP read-only."""

import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys

from . import mail_sync
from .mail_store import MailStore, default_archive_path


def parser_for_cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Hypo-Agent 只读邮箱查询与同步")
    parser.add_argument("--archive-db", help="邮件归档库路径（默认读取 HYPO_MAIL_ARCHIVE_DB）")
    parser.add_argument("--policy", default=os.environ.get("HYPO_MAIL_POLICY") or mail_sync.POLICY_PATH)
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("accounts", help="列出已配置的只读邮箱账号（脱敏，不含口令）")

    search = commands.add_parser("search", help="检索本地邮件归档")
    search.add_argument("query", nargs="?", default="")
    search.add_argument("--account")
    search.add_argument("--sender")
    search.add_argument("--days", type=int, default=30)
    search.add_argument("--important", action="store_true")
    search.add_argument("--limit", type=int, default=10)
    search.add_argument("--live", action="store_true", help="先只读 IMAP 同步再查询")

    read = commands.add_parser("read", help="读取一封归档邮件全文")
    read.add_argument("mail_id")
    read.add_argument("--max-chars", type=int, default=12000)

    sync = commands.add_parser("sync", help="通过可选 Hypo-Mail 插件只读同步邮件到本地归档")
    sync.add_argument("--account")
    sync.add_argument("--days", type=int, default=7)
    return parser


def run(args: argparse.Namespace) -> dict:
    archive_path = Path(args.archive_db).expanduser() if args.archive_db else default_archive_path()
    if args.command == "accounts":
        return mail_sync.list_accounts(archive_path=archive_path, policy_path=args.policy)

    if args.command == "sync":
        if args.days < 1 or args.days > 365:
            raise ValueError("--days 须在 1 到 365 之间")
        return mail_sync.sync_accounts(policy_path=args.policy, archive_path=archive_path, account=args.account, days=args.days)

    if args.command == "search":
        if args.days < 1 or args.days > 365:
            raise ValueError("--days 须在 1 到 365 之间")
        if args.limit < 1 or args.limit > 100:
            raise ValueError("--limit 须在 1 到 100 之间")
        if args.live and (origin := os.environ.get("HYPO_MAIL_ORIGIN")):
            params = dict(query=args.query, account=args.account, sender=args.sender, days=args.days,
                          important=args.important, limit=args.limit, live=True)
            return mail_sync.mail_request(origin, "/v1/mails", slow=True,
                                          params={k: v for k, v in params.items() if v is not None})
        sync_info = None
        if args.live:
            sync_info = mail_sync.sync_accounts(
                policy_path=args.policy, archive_path=archive_path, account=args.account, days=args.days
            )
        items = (
            MailStore(archive_path, read_only=True).search(
                query=args.query,
                account=args.account,
                sender=args.sender,
                days=args.days,
                important_only=args.important,
                limit=args.limit,
            )
            if archive_path.is_file()
            else []
        )
        result = {"source": "mail_archive", "items": items}
        if sync_info is not None:
            result["sync"] = sync_info
        return result

    if args.max_chars < 200 or args.max_chars > 65536:
        raise ValueError("--max-chars 须在 200 到 65536 之间")
    item = MailStore(archive_path, read_only=True).read(args.mail_id, max_chars=args.max_chars) if archive_path.is_file() else None
    if item is None:
        raise LookupError("未找到该邮件")
    return item


def main(argv: list[str] | None = None) -> int:
    args = parser_for_cli().parse_args(argv)
    try:
        result = run(args)
    except (LookupError, ValueError, OSError, sqlite3.Error) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
