"""Command line and service wiring for proactive jobs."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import sys

import httpx

from hypo_agent.config.loader import load
from hypo_agent.gate.secrets import redact_secrets
from hypo_agent.ops_notify.deliver import OpsNotifier
from hypo_agent.outbound.markdown_plain import render_markdown_plain
from hypo_agent.schema import AdapterContent, AdapterSend, AdapterSent, FileRef, PlaceTarget, SendContent, SendRequest, new_id
from .cards import NewsCard, check_link, content_parts, dry_target, forward_body, forward_core, forward_ok, prepare_news
from .family_care import run_family_care
from .idle_scheduler import resolve_idle_tasks, resolve_idle_tasks_document, run_idle_scheduler
from .idle_tasks_doc import parse_idle_tasks_markdown, render_idle_tasks_markdown
from .llm import failure_detail
from .mp_radar import group_candidates, run_mp_radar
from .pulse import run_pulse
from .state import State, stable_key, utc_now
from .usage_stats import collect_usage_stats, format_usage_report
from .x_radar import drain_x_radar_queue, purge_stale_shares, run_x_radar


def _stage_core_images(ctx, image_paths: list[str] | None, request_id: str) -> list[SendContent]:
    if not image_paths:
        return []
    files_root = (ctx.store.path / "files").resolve()
    files_root.mkdir(parents=True, exist_ok=True)
    parts: list[SendContent] = []
    for raw in image_paths:
        src = Path(raw).expanduser()
        if not src.is_file():
            continue
        fid = new_id("fil")
        dest_name = f"{fid}_{src.name}"
        dest = files_root / dest_name
        dest.write_bytes(src.read_bytes())
        ctx.store.files.put(FileRef(id=fid, path=dest_name, name=src.name, mime="image/png",
                                    size=dest.stat().st_size, origin=request_id))
        parts.append(SendContent(type="file", file_id=fid))
    return parts


def core_sender(ctx):
    async def send(channel, place, text, key, *, image_paths: list[str] | None = None, image_first: bool = False,
                   **metadata):
        request_id = "snd_proactive_" + key
        snapshot = ctx.config.current
        link = None
        if metadata:
            binding = next((c for c in snapshot.channels.channels if c.enabled and c.id == channel), None)
            if not binding and channel != "console":
                return False
            text, link, source = prepare_news(binding, text, metadata, ctx=ctx)
            if source:
                if dry_target(snapshot, channel, place):
                    return True
                return await forward_core(ctx, binding, place, source, redact_secrets(text), request_id)
        content = redact_secrets(text)
        previous = ctx.store.sends.get(request_id) if image_paths else None
        images = ([part for part in previous.content if part.type == "file"] if previous is not None
                  else _stage_core_images(ctx, image_paths, request_id))
        parts = content_parts(SendContent, content, images, image_first, link)
        request = SendRequest(id=request_id, trace_id="system", from_node="core", kind="say",
                              target=PlaceTarget(place=f"{channel}:{place}"),
                              content=parts, content_hash=stable_key([content, link.model_dump()] if link else content))
        sent = await ctx.gate.submit(request)
        return sent.status in ("sent", "dry_run")
    return send


def adapter_sender(snapshot, *, files_root: Path | None = None, core_path=None, dry_run=False):
    async def send(channel_id, place, text, key, *, image_paths: list[str] | None = None, image_first: bool = False,
                   **metadata):
        channel = next((item for item in snapshot.channels.channels if item.enabled and item.id == channel_id), None)
        if not channel:
            return False
        text, link, source = prepare_news(channel, text, metadata, snapshot=snapshot)
        text = render_markdown_plain(redact_secrets(text))
        request_id = "snd_proactive_" + key
        preview = dry_run or dry_target(snapshot, channel_id, place)
        if source:
            lookup, body = forward_body(core_path, channel, place, source, text, request_id)
            path = "/v1/wechat/forwards"
        else:
            body = _adapter_request(request_id, place, text, link, image_paths, image_first,
                                    None if preview else files_root)
            path = "/v1/send"
        if preview:
            return True
        async with httpx.AsyncClient(timeout=30, trust_env=False) as http:
            endpoint = channel.endpoint.rstrip("/")
            headers = {"Authorization": f"Bearer {channel.token}"}
            if source and lookup:
                original = await http.get(endpoint + lookup, headers=headers)
                original.raise_for_status()
                check_link(original.json())
            response = await http.post(endpoint + path, headers=headers, json=body)
            response.raise_for_status()
            if source:
                return forward_ok(response.json())
            return bool(AdapterSent.model_validate(response.json()).channel_message_id)
    return send


def _adapter_request(request_id, place, text, link, image_paths, image_first, files_root):
    images = []
    for raw in (image_paths or []):
        src = Path(raw).expanduser().resolve()
        if src.is_file() and files_root is not None:
            files_root.mkdir(parents=True, exist_ok=True)
            fid = "fil_" + stable_key(str(src))[:16]
            rel_name = f"{fid}_{src.name}"
            dest = files_root / rel_name
            dest.write_bytes(src.read_bytes())
            images.append(AdapterContent(type="file", file_id=fid, path=rel_name,
                                         name=src.name, mime="image/png", size=dest.stat().st_size))
    parts = content_parts(AdapterContent, text, images, image_first, link)
    return AdapterSend(snd_id=request_id, place_id=place, content=parts).model_dump(mode="json")


async def run_job(kind, snapshot, directory, *, dry_run=False, core_path=None, sender=None, at=None, clock=None):
    config = snapshot.proactive
    if kind == "mp_radar":
        return await run_mp_radar(snapshot, directory, dry_run=dry_run, at=at)
    if kind == "idle_scheduler":
        notifier = None if config.idle_scheduler.director_owned else OpsNotifier(config_dir=directory)
        return await run_idle_scheduler(
            config.idle_scheduler, config.llm_providers, dry_run=dry_run, notifier=notifier, sender=sender, at=at, clock=clock,
            owner_state=State(config.pulse.state_db_path) if config.pulse.enabled else None,
            core_path=core_path, base_dir=directory.parent, classmate_audit_rules=snapshot.gate.classmate_project_audits,
        )
    notifier = OpsNotifier(config_dir=directory)
    if kind == "x_radar":
        owner = snapshot.notify.important
        return await run_x_radar(config.x_radar, config.llm_providers, dry_run=dry_run,
            collect_mp=lambda now: group_candidates(config.mp_radar, now),
            notifier=notifier, sender=sender, owner_target=(owner.channel_id, owner.place_id), at=at)
    if kind == "x_radar_drip":
        return await drain_x_radar_queue(config.x_radar, dry_run=dry_run, sender=sender, at=at)
    if kind == "family_care":
        return await run_family_care(config.family_care, config.llm_providers, dry_run=dry_run,
                                     core_path=core_path, sender=sender, at=at, clock=clock)
    return await run_pulse(config.pulse, config.llm_providers, checkpoint=kind == "proactive_checkpoint",
                           recap=kind == "proactive_recap", dry_run=dry_run,
                           core_path=core_path, notifier=notifier, sender=sender, at=at)


def _idle_tasks_command(args, config) -> int:
    base_dir = args.config_dir.parent
    if args.export_markdown:
        document = resolve_idle_tasks_document(config, base_dir=base_dir)
        if document.warnings:
            print(json.dumps(document.warnings, ensure_ascii=False), file=sys.stderr)
            return 1
        markdown = render_idle_tasks_markdown(document.tasks, preamble=document.preamble)
        exported = parse_idle_tasks_markdown(markdown)
        expected = [task.model_copy(update={
            "title": task.title.strip(), "prompt": task.prompt.replace("\r\n", "\n").replace("\r", "\n").strip(),
        }) for task in document.tasks]
        if exported.warnings or exported.tasks != expected:
            print("闲时任务无法无损导出为 Markdown", file=sys.stderr)
            return 1
        print(markdown, end="")
        return 0
    tasks, warnings = resolve_idle_tasks(config, base_dir=base_dir)
    if args.json:
        print(json.dumps({
            "tasks": [task.model_dump(mode="json") for task in tasks],
            "warnings": warnings,
            "tasks_file": config.tasks_file,
        }, ensure_ascii=False))
    else:
        for task in tasks:
            checked = "x" if task.enabled else " "
            pools = ", ".join(task.required_pools) or "无"
            preferred = ", ".join(task.preferred_providers) or "无"
            print(f"[{checked}] {task.id}  {task.title}  {task.kind}/{task.approval}  "
                  f"冷却 {task.cooldown_hours}h  额度池 {pools} ({task.pool_strategy})  偏好池 {preferred}")
        for warning in warnings:
            print(f"第 {warning['line']} 行 {warning['heading']}（{warning['reason']}）", file=sys.stderr)
    return int(args.check and bool(warnings))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("pulse", "x-radar", "mp-radar", "family-care", "idle-scheduler"):
        sub = commands.add_parser(name)
        sub.add_argument("--config-dir", type=Path, default=Path("config"))
        sub.add_argument("--dry-run", action="store_true")
        if name == "pulse":
            sub.add_argument("--checkpoint", action="store_true")
            sub.add_argument("--recap", action="store_true")
        elif name == "x-radar":
            mode = sub.add_mutually_exclusive_group()
            mode.add_argument("--drain-only", action="store_true")
            mode.add_argument("--purge-stale-shares", action="store_true", help="仅标记过期群分享，不采集或发送")
    send = commands.add_parser("send", help="发送资讯或转发微信原卡片")
    send.add_argument("--config-dir", type=Path, default=Path("config"))
    send.add_argument("--target", required=True, help="channel_id:place_id")
    send.add_argument("--text", default="")
    send.add_argument("--key", help="重复提交时使用相同的发送编号")
    send.add_argument("--dry-run", action="store_true")
    for field in NewsCard.model_fields:
        send.add_argument("--" + field.replace("_", "-"))
    idle_tasks = commands.add_parser("idle-tasks")
    idle_tasks.add_argument("--config-dir", type=Path, default=Path("config"))
    idle_tasks.add_argument("--json", action="store_true")
    idle_tasks.add_argument("--check", action="store_true")
    idle_tasks.add_argument("--export-markdown", action="store_true")
    usage = commands.add_parser("usage")
    usage.add_argument("--config-dir", type=Path, default=Path("config"))
    usage.add_argument("--data-dir", type=Path)
    usage.add_argument("--hours", type=float, default=24.0)
    usage.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        snapshot = load(args.config_dir)
        if args.command == "idle-tasks":
            return _idle_tasks_command(args, snapshot.proactive.idle_scheduler)
        if args.command == "usage":
            data_dir = args.data_dir or args.config_dir.parent
            if args.data_dir is None and args.config_dir == Path("config") and not (data_dir / "core.db").is_file():
                data_dir = Path("data")
            stats = collect_usage_stats(snapshot=snapshot, data_dir=data_dir, hours=args.hours)
            print(json.dumps(stats, ensure_ascii=False) if args.json else format_usage_report(stats))
            return 0
        kind = args.command.replace("-", "_")
        if args.command == "pulse":
            kind = ("proactive_recap" if args.recap else "proactive_checkpoint" if args.checkpoint
                    else "proactive_pulse")
        elif args.command == "x-radar" and args.purge_stale_shares:
            cfg = snapshot.proactive.x_radar
            now = utc_now()
            if args.dry_run or snapshot.gate.dry_run:
                deadlines = State(cfg.state_db_path).radar_deadlines(cfg.drip_expire_hours)
                print(json.dumps({"would_expire": sum(t <= now for t in deadlines.values())}))
            else:
                print(json.dumps({"expired": purge_stale_shares(cfg, at=now)}))
            return 0
        elif args.command == "x-radar" and args.drain_only:
            kind = "x_radar_drip"
        env_db = os.environ.get("HYPO_AGENT_DB_PATH")
        core_path = Path(env_db).expanduser().resolve() if env_db else args.config_dir.parent / "core.db"
        if (kind == "idle_scheduler" and snapshot.proactive.idle_scheduler.director_owned
                and not (args.dry_run or snapshot.gate.dry_run)):
            parser.error("director_owned 由核心值班调度投递，独立命令请使用 --dry-run 预览")
        sender = adapter_sender(snapshot, files_root=args.config_dir.parent / "files", core_path=core_path,
                                dry_run=args.dry_run)
        if args.command == "send":
            channel, _, place = args.target.partition(":")
            metadata = {k: getattr(args, k) for k in NewsCard.model_fields if getattr(args, k) is not None}
            if not channel or not place or not (args.text.strip() or metadata):
                parser.error("请指定 channel_id:place_id 及文字或卡片")
            key = args.key or stable_key([args.target, args.text, metadata])
            ok = asyncio.run(sender(channel, place, args.text, key, **metadata))
            preview = args.dry_run or dry_target(snapshot, channel, place)
            print(json.dumps({"status": ("dry_run" if preview else "sent") if ok else "failed"}))
            return int(not ok)
        result = asyncio.run(run_job(kind, snapshot, args.config_dir, dry_run=args.dry_run or snapshot.gate.dry_run,
                      core_path=core_path if core_path.is_file() else None,
                      sender=None if kind == "mp_radar" else sender))
    except Exception as exc:
        print(json.dumps(failure_detail(exc, args.command), ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return int(bool(result.get("failures") or result.get("failed") or result.get("status") == "failed"))


if __name__ == "__main__":
    raise SystemExit(main())
