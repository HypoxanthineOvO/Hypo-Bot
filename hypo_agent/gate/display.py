"""请示文字只显示可读名称，不回显机器标识。"""
import re

from .secrets import redact_secrets


def send_part_text(ctx, part, *, empty_text=""):
    if part.type == "text":
        return redact_secrets(part.text) if part.text else empty_text
    if part.type == "sticker":
        return "表情"
    if part.type != "file":
        card = getattr(part, part.type)
        return redact_secrets(card.model_dump_json(exclude_none=True))
    return redact_secrets(ctx.store.files.require(part.file_id).name)


PARAMETER_LABELS = {
    "title": "标题", "date": "日期", "project": "项目", "important": "重要", "time": "时间",
    "end": "结束时间", "location": "地点", "notes": "备注", "text": "回复内容", "message": "消息内容",
    "content": "内容", "id": "条目编号", "op_id": "操作编号", "section": "类型", "account": "账号",
    "session_id": "会话编号", "show_from": "开始显示日期", "time_text": "截止时间", "task_id": "关联待办",
    "sub_id": "子任务", "done": "已完成", "abandoned": "作废",
    "human_acceptance_required": "需要人工验收",
}
def readable(ctx, value, field="", value_names=None):
    hidden = ("hash", "token", "password", "secret", "api_key", "apikey", "authorization", "credential")
    if any(part in field.lower() for part in hidden):
        return "（已隐藏，执行时使用原值）"
    if isinstance(value, dict):
        return {name: readable(ctx, item, name, value_names) for name, item in value.items()}
    if isinstance(value, list):
        return [readable(ctx, item, field, value_names) for item in value]
    if not isinstance(value, str):
        return value
    if value_names is not None:
        value = value_names.get(field, {}).get(value) or value
    for repo in (ctx.store.persons, ctx.store.nodes, ctx.store.files):
        item = repo.get(value)
        if item:
            return getattr(item, "name", "已登记的对象")
    accounts = [(account, person.name) for person in ctx.store.persons.list(limit=None)
                for account in person.accounts if account.account]
    for account, name in accounts:
        qualified = f"{account.channel_id}:{account.account}"
        if qualified in value:
            value = re.sub(rf"(?<![A-Za-z0-9_]){re.escape(qualified)}(?![A-Za-z0-9_-])",
                           lambda _: name, value)
    channel_ids = [re.escape(channel.id) for channel in ctx.config.current.channels.channels]
    if channel_ids:
        prefixes = "|".join(channel_ids)
        value = re.sub(rf"(?<![\w.-])(?:{prefixes}):(?:[a-fA-F0-9]{{16,}}|wxid[_-][A-Za-z0-9_-]+)"
                       r"(?![\w-])", "对应账号", value)
    # Saved approvals can still carry an opaque account from a removed channel.
    value = re.sub(r"(?<![\w.-])[A-Za-z0-9][A-Za-z0-9_.-]*:[a-fA-F0-9]{16,}(?![\w-])", "对应账号", value)
    for account, name in accounts:
        value = value.replace(account.account, name)
    value = re.sub(r"\b[a-fA-F0-9]{32,}\b", "（摘要已隐藏）", value, flags=re.ASCII)
    value = re.sub(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+", "Bearer （已隐藏）", value)
    return re.sub(r"\b(?:ps|nd|fil|snd|cap|ask|dlv|evt|bat|tsk|jr|inq|wxid)_[A-Za-z0-9_]+",
                  "已登记的对象", value, flags=re.ASCII)


def clean_chat_text(ctx, text: str) -> str:
    value = readable(ctx, text)
    value = re.sub(r"（(?:已登记的对象|摘要已隐藏)）|\((?:已登记的对象|摘要已隐藏)\)", "", value)
    value = value.replace("（）", "").replace("()", "")
    lines = [re.sub(r"[^\S\r\n]+", " ", line).strip() for line in value.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def chat_error_reason(ctx, message, fallback):
    text = clean_chat_text(ctx, redact_secrets(message))
    if (text.casefold() in {"", "internal", "internal server error", "[已隐藏密钥]"}
            or text.startswith(("{", "[{", '["', "Traceback"))
            or re.fullmatch(r"[a-z]+(?:_[a-z]+)+", text)):
        return fallback
    return " ".join(text.split())


def nonempty(value):
    if isinstance(value, dict):
        return {key: cleaned for key, item in value.items() if (cleaned := nonempty(item)) is not None} or None
    if isinstance(value, list):
        return [cleaned for item in value if (cleaned := nonempty(item)) is not None] or None
    return (value.strip() or None) if isinstance(value, str) else value


def display_parameter(value):
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, list):
        return "、".join(display_parameter(item) for item in value)
    if isinstance(value, dict):
        return "；".join(f"{PARAMETER_LABELS.get(key, key)}：{display_parameter(item)}" for key, item in value.items())
    return str(value)


def parameter_lines(ctx, args, capability_id, *, value_names=None):
    raw_fields = nonempty(args) or {}
    if not isinstance(raw_fields, dict):
        return []

    fields = readable(ctx, raw_fields, value_names=value_names)
    keys = dict.fromkeys([*PARAMETER_LABELS, *fields])
    return [
        f"• {PARAMETER_LABELS.get(key, key)}：" + display_parameter(fields[key]).replace("\n", "\n  ")
        for key in keys if key in fields
    ]


def approval_explanation(fields, origin=None):
    return f"来源：{origin}" if origin else ""


def approval_origin(ctx, delivery):
    if not delivery:
        return None
    event = next((event for event in reversed(delivery.events) if event.kind == "message"), None)
    person = delivery.person.name if delivery.person else None
    if not person and event and event.sender and event.sender.display_name != event.sender.account:
        person = event.sender.display_name
    place = ctx.store.places.get(delivery.reply_place) if delivery.reply_place else None
    title = place.title if place and place.title != place.place_key.split(":", 1)[-1] else None
    if not title and event and event.place and event.place.title != event.place.id:
        title = event.place.title
    person = readable(ctx, person) if person else None
    title = readable(ctx, title) if title else None
    if person and title and person != title:
        return f"{person}在「{title}」的请求"
    return person or (f"「{title}」" if title else None)
