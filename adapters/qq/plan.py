"""按核心 AdapterSend 展开分段，整单校验成功后才可提交。"""
import re
from pathlib import Path

from hypo_agent.schema import AdapterSend, AgentError
from hypo_agent.shared.qq import is_qq_saved_sticker
from .config import QQChannelBinding


def unqualified(value):
    return re.sub(r"^(qq|qq_owner):", "", value)


def milky_message_prefix(target_id):
    kind, number = target_id.split(":", 1)
    scene = {"c2c": "friend", "group": "group"}[kind]
    return f"milky:{scene}:{number}:"


def matches_message(target_id, mid):
    return re.fullmatch(re.escape(milky_message_prefix(target_id)) + r"[0-9]+", mid) is not None


def local_file(root, part):
    if part.local_path:
        # 目录表情由核心核对范围和摘要，可能位于 data/files 之外。
        path = Path(part.local_path).resolve()
        if path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}:
            raise AgentError("invalid_request", "QQ 本机贴纸需要图片")
    elif part.path:
        path = (root / part.path).resolve()
        if not path.is_relative_to(root.resolve()):
            raise AgentError("forbidden", "QQ 附件不在文件目录内")
    else:
        raise AgentError("invalid_request", "缺少 QQ 附件路径")
    if not path.is_file():
        raise AgentError("not_found", "QQ 附件文件不存在")
    return str(path)


def build_plan(binding: QQChannelBinding, body: AdapterSend, files_root: Path):
    if not binding.allow_send:
        raise AgentError("forbidden", "QQ 渠道只读")
    if not re.fullmatch(r"(group|c2c):[1-9][0-9]*", body.place_id):
        raise AgentError("invalid_request", "QQ 目标需为 group:群号 或 c2c:QQ号")
    if not binding.send_allow_all and body.place_id not in binding.send_allowlist:
        raise AgentError("forbidden", "QQ 目标不在发送白名单")
    options = {}
    if body.reply_to:
        ref = body.reply_to if isinstance(body.reply_to, str) else body.reply_to.messageId
        if not ref or not unqualified(ref):
            raise AgentError("invalid_request", "QQ 引用缺少消息编号")
        mid = unqualified(ref)
        if not matches_message(body.place_id, mid):
            raise AgentError("invalid_request", "QQ 引用必须是同会话的 Milky 消息编号")
        options["quote"] = {"messageId": mid}
    if body.mentions:
        if not body.place_id.startswith("group:"):
            raise AgentError("invalid_request", "QQ 私聊不能 @ 成员")
        users = body.mentions if isinstance(body.mentions, list) else body.mentions.user_ids or []
        users = [unqualified(user) for user in users]
        everyone = bool(getattr(body.mentions, "all", False))
        if (not users and not everyone) or any(not re.fullmatch(r"[1-9][0-9]*", user) for user in users):
            raise AgentError("invalid_request", "QQ 群成员需要数字 QQ 号")
        options["mentions"] = {"users": users, "all": everyone}
    parts = []
    for item in body.content:
        if item.type == "text":
            if (item.text or "").strip():
                parts.append({"kind": "text", "text": item.text, **options})
                options = {}
        elif item.type == "link":
            parts.append({"kind": "link", **item.link.model_dump(
                include={"title", "url", "description"}, exclude_none=True)})
        elif item.type in ("file", "sticker"):
            if not binding.allow_send_files:
                raise AgentError("forbidden", "QQ 渠道未开启文件或贴纸发送")
            if item.source:
                if not is_qq_saved_sticker(item.source):
                    raise AgentError("invalid_request", "QQ 贴纸只支持本机图片或 cf_ 开头的 QQ 收藏编号")
                parts.append({"kind": "sticker", "savedStickerId": item.source.stickerId})
                continue
            kind = item.type
            media = (item.mime or "").partition("/")[0]
            if kind == "file" and not item.as_file:
                if item.as_voice:
                    kind = "voice"
                elif media in ("image", "video"):
                    kind = media
            payload = {"kind": kind, "path": local_file(files_root, item)}
            if item.name:
                payload["filename"] = item.name
            if item.mime:
                payload["mediaType"] = item.mime
            parts.append(payload)
        else:
            raise AgentError("invalid_request", "QQ 不支持此内容类型")
    if not parts or options:
        raise AgentError("invalid_request", "QQ 内容不能为空，引用和 @ 需要非空文字")
    return parts
