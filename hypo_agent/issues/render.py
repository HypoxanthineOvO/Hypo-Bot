from collections import Counter
from datetime import timedelta
import json
import re

from hypo_agent.schema import IssueBoardResult


STATUS_NAMES = {
    "open": "待处理", "investigating": "调查中", "ready_for_verify": "待验证", "closed": "已关闭",
}
RECENTLY_CLOSED = 10
BOARD_LIMIT = 3500


def json_text(value, *, indent=None):
    return json.dumps(value, ensure_ascii=False, indent=indent)


def one_line(text):
    return " ".join(text.split())


def table_cell(text):
    return re.sub(r"([\\|<>&*`_\[\]~])", r"\\\1", one_line(text))


def filename(record):
    return f"issue-{record.seq:04d}.md"


def fenced(value, language="text"):
    length = max((len(run) for run in re.findall(r"`+", value)), default=0)
    fence = "`" * max(3, length + 1)
    return f"{fence}{language}\n{value}\n{fence}"


def index_row(item):
    batch = item.evidence.bat_id if item.evidence else None
    return (f"| #{item.seq} | {item.level} | {STATUS_NAMES[item.status]} | {table_cell(item.title)} | "
            f"{table_cell(batch or '—')} | [问题单](items/{filename(item)}) |")


def render_index(records):
    header = "| 编号 | 级别 | 状态 | 标题 | 关联批次 | 文件 |\n| --- | --- | --- | --- | --- | --- |"
    active = [index_row(item) for item in records if item.status != "closed"]
    closed = sorted((item for item in records if item.closed_at),
                    key=lambda item: (item.closed_at, item.seq), reverse=True)
    recent = [index_row(item) for item in closed[:RECENTLY_CLOSED]]
    return "\n".join(["# 问题与改进", "", f"## 未关闭（{len(active)}）", "", header, *active, "",
                      f"## 最近关闭（{len(recent)} 条，共关闭 {len(closed)} 条）", "", header, *recent, ""])


def render_item(item):
    evidence = item.evidence.model_dump(mode="json") if item.evidence else {}
    raw = evidence.pop("raw_messages", [])
    judges = evidence.pop("judge_summary", [])
    route = evidence.pop("route_summary", None)
    errors = evidence.pop("tool_errors", [])
    metadata = item.model_dump(mode="json", exclude={
        "title", "description", "expected_behavior", "evidence", "notes", "resolution", "regression_candidate",
    })
    notes = "\n\n".join(f"- {entry['at']}\n\n{fenced(entry['text'])}" for entry in item.notes)
    sections = [
        ("基本信息", fenced(json_text(metadata, indent=2), "json")),
        ("问题描述", fenced(item.description)),
        ("期望行为", fenced(item.expected_behavior or "未填写")),
        ("用户原话", "\n\n".join(fenced(text) for text in raw) or "无关联原话。"),
        ("冻结现场", fenced(json_text(evidence, indent=2), "json")),
        ("B2 / B3 判断分布", fenced(json_text(judges, indent=2), "json")),
        ("B4 路由", fenced(json_text(route, indent=2), "json")),
        ("工具、能力与发送错误", fenced(json_text(errors, indent=2), "json")),
        ("备注时间线", notes or "暂无备注。"),
        ("解决说明", fenced(item.resolution) if item.resolution else "待填写。"),
    ]
    if item.regression_candidate:
        sections.append(("回归场景候选", fenced(json_text(item.regression_candidate, indent=2), "json")))
    return f"# #{item.seq} · {table_cell(item.title)}\n\n" + "\n\n".join(
        f"## {heading}\n\n{body}" for heading, body in sections) + "\n"


def text_length(text):
    return len(text.encode("utf-16-le")) // 2


def render_board(records, now):
    active = [item for item in records if item.status != "closed"]
    counts = Counter(item.status for item in active)
    recent = sum(item.closed_at is not None and item.closed_at >= now - timedelta(days=7) for item in records)
    header = [
        "问题与改进",
        " · ".join(f"{STATUS_NAMES[status]} {counts[status]}"
                   for status in ("open", "investigating", "ready_for_verify")),
    ]
    header.append(f"最近 7 天关闭 {recent} 条 · 累计 {len(records)} 条")
    if records:
        last_update = max(item.updated_at for item in records)
        header.append(f"最近更新 {last_update.isoformat(sep=' ', timespec='seconds')}")
    lines = [*header, ""]
    used = text_length("\n".join(lines)) + 1
    reserve = text_length(f"另有 {len(active)} 条未列出") + 1
    for idx, item in enumerate(active):
        title = one_line(item.title)
        line = f"#{item.seq} [{item.level}·{STATUS_NAMES[item.status]}] {title}"
        size = text_length(line) + 1
        if used + size + reserve > BOARD_LIMIT:
            lines.append(f"另有 {len(active) - idx} 条未列出")
            break
        lines.append(line)
        used += size
    return IssueBoardResult(text="\n".join(lines).rstrip(), open_count=len(active), total_count=len(records))
