import argparse
import asyncio
from datetime import datetime
import json
import sys

from . import OpsNotifier, cards
from hypo_agent.schema import AgentError

RENDERERS = {
    "card": cards.render_card,
    "rescue-kills": cards.render_rescue_kills,
    "btrfs-status": cards.render_btrfs_status,
    "heartbeat": cards.render_heartbeat,
    "coding-session": cards.render_coding_session,
    "noon-digest": cards.render_noon_digest,
    "mail-alert": cards.render_mail_alert,
    "agenda-reminder": cards.render_agenda_reminder,
}


def main():
    parser = argparse.ArgumentParser(description="把系统通知发送给本人并归档到 Hypo-Agent")
    parser.add_argument("--kind", default=None)
    parser.add_argument("--severity", choices=("info", "notice", "alert"), default=None)
    parser.add_argument("--topic", default=None)
    parser.add_argument("--dedup-key")
    parser.add_argument("--title")
    parser.add_argument("--bullet", action="append")
    parser.add_argument("--suggestion")
    parser.add_argument("--source")
    parser.add_argument("--json-stdin", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    try:
        payload = json.load(sys.stdin) if args.json_stdin else {}
        if not isinstance(payload, dict):
            raise TypeError
    except (TypeError, ValueError, OSError):
        parser.error("标准输入必须是 JSON 对象")

    payload_kind = payload.pop("kind", None)
    payload_topic = payload.pop("topic", None)
    payload_severity = payload.pop("severity", None)
    payload_dedup = payload.pop("dedup_key", None)
    payload.pop("fallback_text", None)

    raw_kind = args.kind or payload_kind or "card"
    kind = str(raw_kind).replace("_", "-")
    if kind not in RENDERERS:
        parser.error("--kind 可选值为 " + "、".join(RENDERERS))
    topic = args.topic or payload_topic or "ops"
    explicit_severity = args.severity or payload_severity
    if explicit_severity is not None and explicit_severity not in ("info", "notice", "alert"):
        parser.error("--severity 可选值为 info、notice、alert")
    dedup_key = args.dedup_key or payload_dedup
    if not args.dry_run and not dedup_key:
        parser.error("发送通知需要 --dedup-key")

    try:
        if isinstance(payload.get("at"), str):
            payload["at"] = datetime.fromisoformat(payload["at"])
        if args.title is not None:
            payload["title"] = args.title
        if kind == "card":
            if args.bullet is not None:
                payload["bullets"] = args.bullet
            if args.suggestion is not None:
                payload["suggestion"] = args.suggestion
            if args.source is not None:
                payload["source"] = args.source
            payload["alert"] = explicit_severity == "alert"
        elif args.bullet is not None or args.suggestion is not None:
            parser.error("--bullet 与 --suggestion 仅适用于 card")
        html, plain = RENDERERS[kind](**payload)
    except (TypeError, ValueError, KeyError, OSError):
        parser.error("通知内容不正确，请检查所选模板需要的字段")

    severity = explicit_severity or ("alert" if plain.startswith("⚠️ ") else "info")
    if args.dry_run:
        print(plain)
        return 0

    lines = plain.splitlines()
    label = ("编程会话 · " + lines[1].split(" · ", 1)[0] if kind == "coding-session"
             else lines[-1].rsplit(" · ", 1)[0])
    source = args.source or label
    try:
        result = asyncio.run(OpsNotifier().deliver(severity=severity, topic=topic,
            dedup_key=dedup_key, html_text=html, plain_text=plain, source=kind, source_label=source))
    except (AgentError, OSError, ValueError):
        print(json.dumps({"ok": False, "status": "error", "error": "无法保存或投递通知"}, ensure_ascii=False))
        print("无法保存或投递通知，请检查投递配置和通知编号。", file=sys.stderr)
        return 1
    missing = [name for name, ok in (("Telegram", result.telegram_done), ("核心归档", result.core_ok)) if not ok]
    if severity == "alert" and not result.alerted:
        missing.append("本人提醒")
    receipt = {
        "ok": not missing,
        "status": "ok" if not missing else ("partial" if (result.tg_ok or result.core_ok) else "failed"),
        "tg_ok": result.tg_ok,
        "core_ok": result.core_ok,
        "alerted": result.alerted,
    }
    print(json.dumps(receipt, ensure_ascii=False))
    if missing:
        print("未确认 " + "、".join(missing), file=sys.stderr)
    return int(bool(missing))


if __name__ == "__main__":
    raise SystemExit(main())
