import asyncio
from contextlib import ExitStack, contextmanager
import hashlib
import mimetypes
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile, TemporaryDirectory

from hypo_agent.archive.guidance import read_projection
from hypo_agent.gate.peer_quota import consume_image_quota, resolve_requester_key
from hypo_agent.gate.policy import is_owner_target
from hypo_agent.runtime.commentary_hook import cancel_delayed_ack
from hypo_agent.runtime.context_inject import requester_trust
from hypo_agent.schema import *
from hypo_agent.shared.stand_in import still_eligible
from hypo_agent.switchboard.commentary import (
    emit_commentary, is_group_holding, record_owner_outbound, resolve_commentary_place,
)
from hypo_agent.stickers.catalog import MEDIA_SUFFIXES
from hypo_agent.stickers import tools as sticker_tools
from .management import management
from .permissions import remember, require_send_target
from .intent import capability_ask, outbox_result
from . import attachments, channel_v1, contact_requests, conversation, mail_send, qq_query, wechat_query, wechat_actions, wechat_social
from .send_duplicates import IN_FLIGHT, reject_cross_delivery_send, reject_overlapping_send


PRIMARY_WECHAT = (contact_requests.CAPABILITIES.keys() | wechat_social.CAPABILITIES.keys()
                  | {"wechat.forward", "wechat.recall", "stickers.cloud"})


MAX_LOCAL_FILE_BYTES = 100 * 1024 * 1024


def _telegram_group(key):
    channel, _, place_id = key.partition(":")
    chat_id = place_id.split(":", 1)[0]
    if channel in ("tg", "sim_tg") and chat_id.startswith("-") and chat_id[1:].isdecimal():
        return f"{channel}:{chat_id}"
    return None


def _group_label(ctx, key, events):
    place = ctx.store.places.get(key)
    if place is None:
        place = next((event.place for event in reversed(events) if ctx.inbox.event_place(event) == key), None)
    if place is not None:
        if place.kind == "group":
            return f"「{place.title}」（{key}）" if place.title and place.title != key else key
        return None
    place_id = key.partition(":")[2]
    if place_id.endswith("@chatroom") or place_id.startswith("group:") or _telegram_group(key):
        return key
    return None


def _confirm_cross_place(ctx, delivery, args):
    source = delivery.reply_place or next((ctx.inbox.event_place(event) for event in reversed(delivery.events)
                                           if event.place and event.place.kind == "group"), None)
    if args.confirm_cross_place or not source or not isinstance(args.target, PlaceTarget):
        return
    target = args.target.place
    if source == target:
        return
    current_group = _group_label(ctx, source, delivery.events)
    if current_group and (target_group := _group_label(ctx, target, delivery.events)):
        source_id, target_id = source.partition(":")[2], target.partition(":")[2]
        telegram_group = _telegram_group(source)
        if ((source_id.endswith("@chatroom") and source_id == target_id)
                or (telegram_group and telegram_group == _telegram_group(target))
                or ctx.inbox.same_conversation(source, target)):
            return
        raise AgentError("invalid_request", f"当前来话群是 {current_group}，你填的目标群是 {target_group}。"
                         "如果手滑填错请改回当前群；如果确实是跨群转告，请带 confirm_cross_place=true 再调用一次。")


def credential_path(path):
    value = path.as_posix().casefold()
    return (value.endswith((".pem", ".key"))
            or any(marker in value for marker in ("/.ssh/id_", ".credentials", "shadow", "token", ".env")))


def check_regular_file(info):
    if not stat.S_ISREG(info.st_mode):
        raise AgentError("invalid_request", "本机附件必须是普通文件")
    if info.st_size > MAX_LOCAL_FILE_BYTES:
        raise AgentError("invalid_request", "本机附件不能超过 100 MB")


def stage_local_file(ctx, delivery_id, local_path, owner, effect_id, cleanup):
    root = ctx.store.path / "files"
    try:
        source = Path(local_path).expanduser()
        path = source.resolve()
        if not owner and (credential_path(source.absolute()) or credential_path(path)):
            raise AgentError("forbidden", "疑似凭据文件只能发送给本人")
        check_regular_file(path.stat())
        with TemporaryDirectory(dir=root) as staging_dir:
            with (os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as handle,
                  NamedTemporaryFile(dir=staging_dir, delete=False) as staged):
                check_regular_file(os.fstat(handle.fileno()))
                digest = hashlib.sha256()
                size = 0
                while chunk := handle.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_LOCAL_FILE_BYTES:
                        raise AgentError("invalid_request", "本机附件不能超过 100 MB")
                    digest.update(chunk)
                    staged.write(chunk)
            # A repeat in the same delivery with identical bytes and name can reuse the attachment.
            fid = effect_id(f"{delivery_id}:{digest.hexdigest()}:{path.name}", "fil")
            basename = path.name.replace("\\", "_")
            name = f"{fid}_{basename}"
            if len(os.fsencode(name)) > os.pathconf(root, "PC_NAME_MAX"):
                name = fid + Path(basename).suffix[:32]
            destination = root / name
            if not (ctx.store.files.get(fid) and destination.is_file() and not destination.is_symlink()):
                os.replace(staged.name, destination)
                cleanup.callback(destination.unlink, missing_ok=True)
                ctx.store.files.put(FileRef(id=fid, path=name, name=path.name, size=size,
                    mime=mimetypes.guess_type(path.name)[0] or "application/octet-stream", origin=delivery_id))
        return SendContent(type="file", file_id=fid)
    except FileNotFoundError:
        raise AgentError("not_found", "本机附件不存在") from None
    except PermissionError:
        raise AgentError("forbidden", "无权读取或暂存本机附件") from None
    except (RuntimeError, ValueError):
        raise AgentError("invalid_request", "本机附件路径无效") from None
    except OSError:
        raise AgentError("unavailable", "无法读取或暂存本机附件") from None


def outbox_content(ctx, delivery, args, effect_id):
    with _staged_content(ctx, delivery, args, effect_id) as content:
        return content


@contextmanager
def _staged_content(ctx, delivery, args, effect_id):
    if all(not part.local_path and not part.thumbnail_path for part in args.content):
        yield args.content
        return
    owner = is_owner_target(ctx, args.target)
    with ExitStack() as cleanup:
        with ctx.store.transaction():
            yield [
                _stage_outbox_part(ctx, delivery, part, owner, effect_id, cleanup)
                if part.local_path or part.thumbnail_path else part
                for part in args.content
            ]
        cleanup.pop_all()


def _stage_outbox_part(ctx, delivery, part, owner, effect_id, cleanup):
    if part.type == "sticker" and Path(part.local_path).suffix.lower() not in MEDIA_SUFFIXES:
        raise AgentError("invalid_request", "表情只支持本机图片、GIF、MOV 或 MP4")
    updates = {}
    if part.local_path:
        staged = stage_local_file(ctx, delivery.id, part.local_path, owner, effect_id, cleanup)
        updates.update(local_path=None, file_id=staged.file_id)
    if part.thumbnail_path:
        thumb = stage_local_file(ctx, delivery.id, part.thumbnail_path, owner, effect_id, cleanup)
        updates["thumbnail_path"] = ctx.store.files.require(thumb.file_id).path
    return part.model_copy(update=updates)


def _is_image_attachment(ctx, original, staged):
    if original.type == "sticker":
        return original.local_path is not None
    if original.type != "file":
        return False
    if original.local_path and (mimetypes.guess_type(original.local_path)[0] or "").startswith("image/"):
        return True
    record = ctx.store.files.get(staged.file_id) if staged.file_id else None
    return bool(record and record.mime.casefold().startswith("image/"))


def _reserve_peer_images(ctx, delivery, request, original_content):
    meta = ctx.behavior.delivery_meta(delivery)
    if not ctx.behavior.enabled("peer_quota", meta.config_version):
        return
    count = sum(_is_image_attachment(ctx, part, staged)
                for part, staged in zip(original_content, request.content))
    if not count or requester_trust(ctx, delivery) == "owner":
        return
    requester_key = resolve_requester_key(ctx, delivery)
    if requester_key is None:
        return
    # Match Gate's delivery/target/content deduplication, including retries before Gate persists the send.
    reservation = hashlib.sha256(
        f"{delivery.id}:{request.target.model_dump_json()}:{request.content_hash}".encode()
    ).hexdigest()
    key = f"peer_quota:image_send:{reservation}"
    now = ctx.now()
    with ctx.store.transaction():
        if ctx.store.db.execute("SELECT 1 FROM meta WHERE key=?", (key,)).fetchone() or any(
            old.target == request.target and old.content_hash == request.content_hash
            for old in ctx.store.sends.list(dlv_id=delivery.id, limit=None)
        ):
            return
        for _ in range(count):
            allowed, _, _ = consume_image_quota(ctx, requester_key, now)
            if not allowed:
                raise AgentError("rate_limited", "这位群友今天的生图额度（每天 3 张）已用完，明天再试吧")
        ctx.store.db.execute("INSERT INTO meta(key,value) VALUES(?,?)", (key, "true"))


async def dispatch(self, node, delivery, name, args, key):
    ctx = self.ctx
    if name.startswith("issue."):
        if not ctx.config.current.features.issues:
            raise AgentError("not_found", "问题单功能未启用")
        from hypo_agent.issues.service import IssueService
        issues = IssueService(ctx)
        if name == "issue.create":
            return issues.create(args, delivery=delivery, tool_key=key)
        if name == "issue.update":
            return issues.update(args, tool_key=key)
        if name == "issue.close":
            return issues.close(args, tool_key=key)
        return issues.list(args)
    if name == "context.messages":
        return conversation.messages(ctx, node, delivery, args)
    if name == "context.notices":
        return conversation.notices(ctx, node, delivery, args)
    if name == "task.list":
        return conversation.tasks(ctx, node, args)
    if name == "archive.search":
        return await ctx.archive.search(args, node.id, delivery=delivery)
    if name == "archive.read":
        if projection := read_projection(ctx, node, delivery, args.id):
            return projection
        if summary := conversation.place_summary(ctx, node, delivery, args.id):
            return summary
        if file := ctx.store.files.get(args.id):
            return await attachments.read_registered(
                ctx, node, delivery, file,
                original=args.original,
                page_start=args.page_start,
                page_end=args.page_end,
                offset=args.offset,
                limit=args.limit,
            )
        return await ctx.archive.read(args, node.id, delivery=delivery)
    if name == "archive.write":
        if args.kind == "correction":
            from hypo_agent.archive.corrections import record
            quote = record(ctx, args, node, delivery)
            return ArchiveWriteResult(id=quote.id, version=1)
        if args.kind == "deadline":
            from hypo_agent.archive.deadlines import record
            return record(ctx, node, delivery, args)
        if args.kind == "guide":
            return await ctx.archive.write(args, node.id, delivery.trace_id, delivery_id=delivery.id,
                ask_id=self.effect_id(key, "ask"), notify=False)
        return await ctx.archive.write(args, node.id, delivery.trace_id, delivery_id=delivery.id)
    if name == "capability.list":
        channels = [c for c in ctx.config.current.channels.channels if c.enabled and c.kind == "real"]
        adapters = {attachments.attachment_adapter(c, ctx) for c in channels}
        builtins = [cap for adapter, cap in attachments.REFETCH_CAPABILITIES.items() if adapter in adapters]
        if ctx.config.current.features.stickers:
            builtins.extend(sticker_tools.CAPABILITIES.values())
        if "wechat" in adapters:
            writable = any(c.seen_from == "assistant" and attachments.attachment_adapter(c, ctx) == "wechat"
                           for c in channels)
            if writable:
                builtins.extend(contact_requests.CAPABILITIES.values())
            builtins.extend(cap for cap in wechat_social.CAPABILITIES.values()
                            if writable or cap.id in ("wechat.moments.list", "wechat.moments.interact"))
            builtins.extend(cap for cap in wechat_actions.CAPABILITIES.values() if cap.effect == "read" or writable)
        for provider in (wechat_query, qq_query):
            builtins.extend(cap for key, cap in provider.CAPABILITIES.items()
                            if key.partition(".")[0] in adapters and provider.visible_to(node, key))
        if "channel_v1" in adapters:
            v1_caps, _ = await channel_v1.list_capabilities(ctx, node=node)
            builtins.extend(v1_caps)
        ids = ({cap.id for cap in attachments.REFETCH_CAPABILITIES.values()} | sticker_tools.CAPABILITIES.keys()
               | wechat_social.CAPABILITIES.keys() | wechat_actions.CAPABILITIES.keys() | contact_requests.CAPABILITIES.keys()
               | wechat_query.CAPABILITIES.keys() | qq_query.CAPABILITIES.keys() | channel_v1.STATIC_IDS)
        ids.update(cap.id for cap in builtins)
        registered = [cap for cap in ctx.capability.list(args.query) if cap.id not in ids
                      and (cap.id != "mail.send" or contact_requests.is_primary_director(node))]
        registered.extend(cap for cap in builtins
                          if (cap.id not in PRIMARY_WECHAT or contact_requests.is_primary_director(node))
                          and args.query.casefold() in (cap.id + cap.title + cap.description).casefold())
        return CapabilityListResult(capabilities=registered)
    if name == "capability.call":
        if (args.capability_id in PRIMARY_WECHAT or args.capability_id in channel_v1.PRIMARY_ONLY) and not contact_requests.is_primary_director(node):
            raise AgentError("forbidden", "此能力仅限主主任使用")
        if args.capability_id in wechat_social.CAPABILITIES:
            return await wechat_social.run(ctx, node, delivery, args.capability_id, args.args,
                                           self.effect_id(key, "cap"), stage_local_file, self.effect_id)
        if args.capability_id in wechat_actions.CAPABILITIES:
            return await wechat_actions.run(ctx, node, delivery, args.capability_id, args.args,
                                            self.effect_id(key, "cap"))
        if args.capability_id in sticker_tools.CAPABILITIES:
            if not ctx.config.current.features.stickers:
                raise AgentError("not_found", "表情功能未启用")
            return await sticker_tools.call(
                ctx, node, delivery, args.capability_id, args.args,
                effect_id=self.effect_id(key, "cap"),
                refetch_fn=attachments.refetch,
                channel_for_fn=wechat_query.channel_for,
                visible_message_fn=wechat_query.visible_message,
            )
        for provider in (wechat_query, qq_query):
            if args.capability_id in provider.CAPABILITIES:
                return await provider.run(ctx, node, delivery, args.capability_id, args.args)
        if args.capability_id in contact_requests.CAPABILITIES:
            return await contact_requests.run(ctx, node, delivery, args.capability_id, args.args)
        if args.capability_id in channel_v1.STATIC_IDS:
            result = await channel_v1.run_static(ctx, node, delivery, args.capability_id, args.args)
            remember(ctx, node, delivery, result.labels)
            return result
        if channel_v1.channels(ctx):
            v1_channel, v1_caps, v1_spec = await channel_v1.resolve_extension(
                ctx, args.capability_id, args.args.get("channel_id") if isinstance(args.args, dict) else None
            )
            if v1_spec is not None:
                result = await channel_v1.run_extension(ctx, node, delivery, v1_channel, v1_caps, v1_spec, args.args)
                remember(ctx, node, delivery, result.labels)
                return result
        for adapter, capability in attachments.REFETCH_CAPABILITIES.items():
            if args.capability_id == capability.id:
                return await attachments.refetch(ctx, node, delivery, args.args, adapter=adapter)
        params = args.args
        if args.capability_id == "mail.send":
            params = mail_send.prepare(ctx, node, delivery, params, stage_local_file, self.effect_id)
        call = await ctx.capability.call(CapCall(id=self.effect_id(key, "cap"),
            trace_id=delivery.trace_id, dlv_id=delivery.id, from_node=node.id,
            capability_id=args.capability_id, args=params, status="received"))
        if call.status == "waiting_ask":
            ask = capability_ask(ctx, call.id)
            if not ask:
                raise AgentError("internal", "能力调用等待同意，但没有找到对应请示")
            return CapabilityCallResult(status="waiting_ask", ask_id=ask.id)
        if call.status != "ok":
            error = call.last_error or Error(code="unavailable", message="能力尚未执行完成")
            raise AgentError(error.code, error.message, error.retryable)
        remember(ctx, node, delivery, call.labels)
        return CapabilityCallResult(status="ok", data=call.result, labels=call.labels)
    if name == "commentary.say":
        if (args.target_place and args.target_place == delivery.reply_place
                and is_group_holding(args.text)
                and (target := ctx.store.places.get(args.target_place)) and target.kind == "group"):
            place = args.target_place
        else:
            place = resolve_commentary_place(ctx, trace_id=delivery.trace_id,
                                             target_place=args.target_place, delivery=delivery)
        if not place:
            return CommentarySayResult(status="skipped", reason="没有可用于中间播报的场所")
        return await emit_commentary(ctx, trace_id=delivery.trace_id, place_key=place, text=args.text,
                                     stage=args.stage, dlv_id=delivery.id, dedup_seed=key)
    facts = delivery.facts or {}
    followup_id = facts.get("followup_id") if facts.get("type") == "followup_due" else None
    if followup_id and name in ("ask.owner", "outbox.send") and not hasattr(ctx, "submit_reminder"):
        raise AgentError("unavailable", "跟进计时器正在恢复，请稍后重试", True)
    if name == "outbox.send":
        _confirm_cross_place(ctx, delivery, args)
        if facts.get("stand_in") and not still_eligible(ctx, delivery, getattr(args.target, "place", None)):
            raise AgentError("forbidden", "代接条件已变或目标不匹配，停止发送")
        if followup_id and (preview := facts.get("stand_in_candidate")):
            if not is_owner_target(ctx, args.target):
                raise AgentError("forbidden", "代接预告只能通知本人")
            line = preview["preview_text"]
            if not any(line in (part.text or "") for part in args.content):
                args = args.model_copy(update={"content": [*args.content, SendContent(type="text", text=line)]})
        require_send_target(node, getattr(args.target, "place", None), notify_owner=args.kind == "notify_owner")
        if isinstance(args.target, OwnerTarget) and args.target.owner_tier == "nightly" and any(
                part.type == "sticker" for part in args.content):
            raise AgentError("invalid_request", "晚间文字汇总不支持表情，请指定微信会话")
        if args.reply_to or args.mentions:
            channel_id = (getattr(args.target, "place", "") or "").partition(":")[0]
            channel = next((c for c in ctx.config.current.channels.channels if c.id == channel_id), None)
            adapter = attachments.attachment_adapter(channel, ctx) if channel else None
            args = await wechat_query.prepare_send(
                ctx, node, delivery, args, adapter,
                include_simulated=bool(channel and channel.kind == "simulated"),
            )
        lock = ctx.tools.outbox_locks.setdefault(delivery.id, asyncio.Lock())
        # A retry that arrived while a send was pending uses the in-flight guard after the lock releases.
        in_flight = {send.id: send.status for send in ctx.store.sends.list(dlv_id=delivery.id, limit=None)
                     if send.status in IN_FLIGHT} if lock.locked() else {}
        async with lock:
            request = None
            pending_id = None
            # 跨派送在途占位从登记那一刻起由同一个 finally 清理：额度、准备、Gate 中的任何异常或早退都不会遗留。
            try:
                with _staged_content(ctx, delivery, args, self.effect_id) as content:
                    serialized = ("group:" if args.as_group else "") + "".join(c.model_dump_json() for c in content)
                    content_hash = hashlib.sha256(serialized.encode()).hexdigest()
                    request = SendRequest(id=self.effect_id(key, "snd"), trace_id=delivery.trace_id,
                        dlv_id=delivery.id, from_node=node.id, content_hash=content_hash, content=content,
                        **args.model_dump(exclude={"content", "confirm_cross_place", "reply_to", "mentions"}))
                    reject_overlapping_send(ctx, request, in_flight)
                    if not ctx.store.sends.get(request.id):
                        # 检查与登记之间没有 await：并发的同文请求一定能看到这条在途意图。
                        reject_cross_delivery_send(ctx, request, ctx.tools.cross_pending.values())
                        ctx.tools.cross_pending[request.id] = request
                        pending_id = request.id
                    if ctx.gate.cancel_stale_send(request):
                        return outbox_result(request)
                    try:
                        _reserve_peer_images(ctx, delivery, request, args.content)
                    except ValueError as exc:
                        ctx.behavior.effect("peer_quota", "reserve_images", ctx.behavior.delivery_meta(delivery),
                                            "fault", type(exc).__name__)
                if args.kind in ("say", "file") and (
                    is_owner_target(ctx, args.target)
                    or getattr(args.target, "place", None) == delivery.reply_place
                ):
                    cancel_delayed_ack(ctx, delivery.trace_id, mark_replied=True)
                if node.session_ref:
                    ctx.store.remember_send_session(request.id, node.session_ref)
                if followup_id and is_owner_target(ctx, request.target):
                    request = await ctx.submit_reminder(followup_id, request=request)
                else:
                    request = await ctx.gate.submit(request)
            finally:
                if pending_id is not None:
                    ctx.tools.cross_pending.pop(pending_id, None)
        if (args.kind in ("say", "file") and request.status in ("approved", "sending", "sent", "dry_run")
                and is_owner_target(ctx, args.target)):
            record_owner_outbound(ctx, delivery.trace_id)
        return outbox_result(request)
    if name == "ask.owner":
        relay = ctx.gate.is_reply_ask(args)
        if relay and (reply := ctx.inbox.owner_reply_for_delivery(delivery)):
            ctx.inbox.log_owner_already_replied(delivery.trace_id, reply, dlv_id=delivery.id)
            raise AgentError("invalid_request", "本人已经回复原消息，无需请示代回")
        cancel_delayed_ack(ctx, delivery.trace_id, mark_replied=True)
        ask_id = self.effect_id(key, "ask")
        ask = await ctx.gate.ask(delivery.trace_id, node.id, args, ask_id=ask_id, notify=False)
        if followup_id:
            await ctx.submit_reminder(followup_id, ask=ask, delivery_id=delivery.id)
        if relay:
            ctx.gate.meta_put("gate:reply_ask_delivery:" + ask.id, delivery.id)
        return AskOwnerResult(ask_id=ask.id)
    if name in ("people.propose", "node.propose"):
        from .proposals import people, node_or_place
        proposal = people if name == "people.propose" else node_or_place
        return await proposal(ctx, node, delivery, args,
                              ask_id=self.effect_id(key, "ask"), notify=False)
    if name == "owner.delegation":
        from .delegation import owner_delegation
        return owner_delegation(ctx, node, delivery, args)
    if name == "grant.standing":
        from .standing_grants import standing_grant
        return standing_grant(ctx, node, delivery, args)
    return await management(ctx, node, delivery, name, args, self.effect_id(key, "tsk"),
                            self.effect_id(key, "dlv"))
