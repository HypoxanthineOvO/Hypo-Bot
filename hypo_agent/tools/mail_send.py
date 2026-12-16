"""Resolve user-visible file references before submitting a mail capability."""

from contextlib import ExitStack
import hashlib
import os
from pathlib import Path
import stat

from hypo_agent.schema import AgentError
from hypo_agent.shared.provenance import _is_all_owner_delivery
from .attachments import authorize_file_ref
from .contact_requests import is_primary_director

MAX_BYTES = 20 * 1024 * 1024


def _snapshot(ctx, ref, remaining):
    root = (ctx.store.path / "files").resolve()
    relative = Path(ref.path)
    path = root / relative
    if (relative.is_absolute() or ".." in relative.parts or path.resolve() != path
            or ref.size > remaining):
        raise AgentError("forbidden", "附件须位于核心文件区，整封邮件不能超过 20 MiB")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size != ref.size:
            raise AgentError("forbidden", "附件大小或文件类型已变化")
        data = handle.read(ref.size + 1)
    if len(data) != ref.size:
        raise AgentError("forbidden", "读取时附件已变化")
    ctx.gate.check_mail_text(ref.name)
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        ctx.gate.check_mail_text(data.decode("utf-16"))
    elif b"\0" not in data or ref.mime.startswith("text/") or path.suffix.lower() in {".txt", ".json", ".md"}:
        ctx.gate.check_mail_text(data.decode("utf-8", errors="ignore").replace("\0", ""))
    return dict(path=ref.path, name=ref.name, mime=ref.mime, size=ref.size,
                sha256=hashlib.sha256(data).hexdigest())


def prepare(ctx, node, delivery, arguments, stage_local_file, effect_id):
    if (not is_primary_director(node) or delivery.expect == "note"
            or not _is_all_owner_delivery(ctx, delivery)):
        raise AgentError("forbidden", "只有主主任能按本人私聊指示发邮件")
    args = dict(arguments)
    if type(args.get("dry_run", False)) is not bool:
        raise AgentError("invalid_request", "dry_run 必须是布尔值")
    if ctx.gate.dry_run(dlv_id=delivery.id):
        args["dry_run"] = True
    for field in ("subject", "body", "html"):
        if args.get(field) is not None:
            ctx.gate.check_mail_text(args[field])
    parts = args.get("attachments", [])
    if not isinstance(parts, list) or len(parts) > 100:
        raise AgentError("invalid_request", "附件参数应为列表，最多 100 件")
    staged = []
    remaining = MAX_BYTES
    with ExitStack() as cleanup, ctx.store.transaction():
        for part in parts:
            if not isinstance(part, dict) or set(part) not in ({"local_path"}, {"file_id"}):
                raise AgentError("invalid_request", "每个附件只填 file_id 或 local_path")
            if "local_path" in part:
                source = part["local_path"]
                if not isinstance(source, str) or not Path(source).is_absolute():
                    raise AgentError("invalid_request", "本机附件须指定绝对路径")
                file_id = stage_local_file(ctx, delivery.id, source, False, effect_id, cleanup).file_id
            else:
                file_id = part["file_id"]
            if not isinstance(file_id, str) or not (ref := ctx.store.files.get(file_id)):
                raise AgentError("not_found", "找不到该附件")
            visible = authorize_file_ref(ctx, node, delivery, ref)
            if any(ctx.gate.rule_for(label).never for label in visible.labels):
                raise AgentError("forbidden", "此附件禁止外发")
            try:
                staged.append(_snapshot(ctx, ref, remaining))
            except (OSError, ValueError, RuntimeError):
                raise AgentError("forbidden", "无法核验邮件附件") from None
            remaining -= ref.size
        if parts:
            args["attachments"] = staged
        if not args.get("dry_run"):
            # A retry with a fresh tool ID in the same delivery must not resubmit an uncertain message.
            for old in ctx.store.cap_calls.list(dlv_id=delivery.id, capability_id="mail.send", limit=None):
                old_failed = isinstance(old.result, dict) and old.result.get("status") == "failed"
                if old.args == args and old.status not in ("failed", "denied") and not old_failed:
                    raise AgentError("duplicate", "本轮已提交相同邮件，请核对原回执，禁止重复发送")
        cleanup.pop_all()
    return args
