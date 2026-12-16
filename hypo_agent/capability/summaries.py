"""能力摘要说清要点，完整结构另放 result。"""
from datetime import datetime
from decimal import Decimal, InvalidOperation
from hypo_agent.shared.text_budget import fit_text, listed
from hypo_agent.timezones import get_timezone

PREVIEW_KEYS = 24
PREVIEW_ITEMS = 12
PREVIEW_VALUE_CHARS = 2000

NAMES = {"lessons": "课程", "payments": "付款", "amount": "金额", "teacher": "老师",
    "at": "时间", "status": "状态", "stage": "阶段", "project": "项目", "title": "标题",
    "created": "已创建", "dry_run": "演习", "cap_id": "调用编号", "lesson_id": "课程编号",
    "args": "参数", "id": "编号", "files": "附件", "confirmed": "已确认"}


def preview(value, depth=0):
    if depth > 4:
        return "内容已省略"
    if isinstance(value, dict):
        parts = []
        for key, item in list(value.items())[:PREVIEW_KEYS]:
            if key == "files":
                files = item if isinstance(item, list) else []
                names = [str(f.get("name", "未命名附件")) for f in files if isinstance(f, dict)]
                parts.append("附件：" + "、".join(names))
            else:
                parts.append(f"{NAMES.get(key, key)}：{preview(item, depth + 1)}")
        if note := listed(value, PREVIEW_KEYS):
            parts.append(f"字段{note}，完整内容见 result")
        return "；".join(parts)
    if isinstance(value, list):
        text = " / ".join(preview(item, depth + 1) for item in value[:PREVIEW_ITEMS])
        return text + (f"（{note}）" if (note := listed(value, PREVIEW_ITEMS)) else "")
    if isinstance(value, bool):
        return "是" if value else "否"
    text = NAMES.get(str(value), str(value))
    return fit_text(text, PREVIEW_VALUE_CHARS, how="result")


def payment_summary(payments):
    text = f"{len(payments)} 笔付款"
    currencies = {str(p.get("currency", "")) for p in payments if isinstance(p, dict)}
    if len(currencies) > 1:
        return text + "（涉及多种币种）"
    try:
        amounts = [Decimal(str(p["amount"])) for p in payments]
        if not all(amount.is_finite() for amount in amounts):
            return text
        total = format(sum(amounts, Decimal(0)), "f")
    except (InvalidOperation, TypeError, KeyError):
        return text
    if "." in total:
        total = total.rstrip("0").rstrip(".")
    unit = next(iter(currencies), "")
    return text + f"，合计 {total}" + (f" {unit}" if unit else "")


def updated_at(value, zone=None):
    try:
        at = datetime.fromisoformat(str(value))
        if at.tzinfo:
            at = at.astimezone(zone or get_timezone())
        return f"更新于 {at.month} 月 {at.day} 日 {at:%H:%M}"
    except ValueError:
        return f"更新于 {preview(value)}"


def result_summary(capability_id, value, zone=None):
    if value is None:
        return None
    if not isinstance(value, dict):
        return preview(value)
    if value.get("dry_run") is True:
        return "演习：未实际执行"
    if isinstance(value.get("lessons"), list):
        return f"{len(value['lessons'])} 节课"
    if isinstance(value.get("payments"), list):
        return payment_summary(value["payments"])
    if capability_id == "booking.lessons.create" and value.get("created") is True:
        return "已登记 1 节课"
    if capability_id == "project.sessions.recent" and ("stage" in value or "status" in value):
        parts = [f"{NAMES[key]}：{preview(value[key])}" for key in ("stage", "status") if key in value]
        if value.get("at"):
            parts.append(updated_at(value["at"], zone))
        return "；".join(parts)
    if capability_id == "project.files.get" and isinstance(value.get("files"), list):
        files = value["files"]
        names = [str(f.get("name", "未命名附件")) for f in files if isinstance(f, dict)]
        return f"{len(files)} 个附件" + ("：" + "、".join(names) if names else "")
    return preview(value)
