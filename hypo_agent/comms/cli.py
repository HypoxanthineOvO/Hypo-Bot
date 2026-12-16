"""命令行入口。标准输出只写一份 JSON。"""
import argparse
import asyncio
import json
import math
import sys

from ..brand import APP_NAME
from .client import CommsClient, CommsClientError
from .models import CLOSED


def add_caller(parser):
    parser.add_argument("--harness", default="script")
    parser.add_argument("--session-id")
    parser.add_argument("--title")
    parser.add_argument("--idempotency-key")


def caller(args):
    return dict(harness=args.harness, session_id=args.session_id, title=args.title)


def parser_for_cli():
    parser = argparse.ArgumentParser(description=f"{APP_NAME} 通信总机")
    parser.add_argument("--url", help="默认读取 HYPO_COMMS_URL")
    parser.add_argument("--config-dir", help="HYPO_COMMS_TOKEN 缺省时从 runtime.yaml 读取控制台令牌")
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("ask", "send"):
        sub = commands.add_parser(command)
        sub.add_argument("to")
        sub.add_argument("text")
        add_caller(sub)
        sub.add_argument("--context")
        sub.add_argument("--intent")
        sub.add_argument("--thread-id")
        sub.add_argument("--verbatim", action="store_true")
        if command == "ask":
            sub.add_argument("--option", action="append", default=[])
            sub.add_argument("--expected-answer")
            sub.add_argument("--ttl-s", type=int, default=86400)
            sub.add_argument("--on-timeout", choices=("notify_owner", "expire"), default="notify_owner")
            sub.add_argument("--return-to", choices=("wait", "dsh_session", "webhook", "none"), default="wait")
            sub.add_argument("--return-session-id")
            sub.add_argument("--webhook-url")
    for command in ("wait", "status", "cancel"):
        sub = commands.add_parser(command)
        sub.add_argument("id")
        if command == "wait":
            sub.add_argument("--timeout", type=float, help="总等待秒数")
        if command == "cancel":
            sub.add_argument("--reason")
    listing = commands.add_parser("list")
    listing.add_argument("--status", choices=("sent", "waiting_reply", "answered", "timed_out", "cancelled"))
    listing.add_argument("--session-id")
    listing.add_argument("--place-key")
    listing.add_argument("--limit", type=int, default=50)
    listing.add_argument("--offset", type=int, default=0)
    direct = commands.add_parser("direct-notice")
    direct.add_argument("to")
    direct.add_argument("text")
    direct.add_argument("--reason", required=True)
    direct.add_argument("--message-id")
    add_caller(direct)
    msearch = commands.add_parser("memory-search")
    msearch.add_argument("query", nargs="?", default="")
    msearch.add_argument("--kinds")
    msearch.add_argument("--limit", type=int, default=20)
    mread = commands.add_parser("memory-read")
    mread.add_argument("kind")
    mread.add_argument("id")
    return parser


async def run(args):
    client = CommsClient(url=args.url, config_dir=args.config_dir)
    command = args.command
    if command in ("ask", "send"):
        payload = dict(to=args.to, text=args.text, caller=caller(args),
                       context=args.context, intent=args.intent, thread_id=args.thread_id,
                       verbatim=args.verbatim, idempotency_key=args.idempotency_key)
        if command == "ask":
            payload.update(mode="choose" if args.option else "ask", options=args.option,
                           expected_answer=args.expected_answer, ttl_s=args.ttl_s, on_timeout=args.on_timeout,
                           return_to=dict(kind=args.return_to, session_id=args.return_session_id,
                                          webhook_url=args.webhook_url))
        else:
            payload.update(mode="notify", return_to={"kind": "none"})
        return await client.ask(payload)
    if command == "wait":
        if args.timeout is not None and (not math.isfinite(args.timeout) or args.timeout <= 0):
            raise CommsClientError("--timeout 须为正数")
        try:
            async with asyncio.timeout(args.timeout):
                while True:
                    result = await client.wait(args.id, min(30, args.timeout or 30))
                    if result["status"] in CLOSED:
                        return result
        except TimeoutError:
            raise CommsClientError("等待答复超时") from None
    if command == "status":
        return await client.status(args.id)
    if command == "cancel":
        return await client.cancel(args.id, args.reason)
    if command == "list":
        return await client.list(status=args.status, session_id=args.session_id, place_key=args.place_key,
                                 limit=args.limit, offset=args.offset)
    if command == "memory-search":
        return await client.memory_search(query=args.query, kinds=args.kinds, limit=args.limit)
    if command == "memory-read":
        return await client.memory_read(args.kind, args.id)
    return await client.direct_notice(dict(to=args.to, text=args.text, reason=args.reason,
        message_id=args.message_id, caller=caller(args), idempotency_key=args.idempotency_key))


def main(argv=None):
    args = parser_for_cli().parse_args(argv)
    try:
        result = asyncio.run(run(args))
    except CommsClientError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0
