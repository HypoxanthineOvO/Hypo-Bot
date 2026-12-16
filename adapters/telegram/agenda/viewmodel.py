"""Visible agenda content and its time-dependent, deterministic signature."""
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from html import escape
from zoneinfo import ZoneInfo

from hypo_agent.shared.text_budget import fit_text

from .works_client import WorksConflict, fingerprint, item_status, locate

TZ = ZoneInfo("Asia/Shanghai")
PAGE_SIZE = 10
NOTES_CHARS = 3000
STATUS = {"pending": "待处理", "done": "✓ 已完成", "skipped": "⊘ 本次不去", "abandoned": "已放弃"}


def day_view(day, *, page=0, processed=False):
    return {"mode": "day", "date": day.isoformat() if isinstance(day, date) else day,
            "page": page, "processed": processed}


def _units(text):
    return len(escape(text).encode("utf-16-le")) // 2


def _clip(text, limit):
    if _units(text) <= limit:
        return text
    used = 1
    for index, char in enumerate(text):
        used += _units(char)
        if used > limit:
            return text[:index] + "…"
    return text


def one_line(value, limit=None):
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return _clip(text, limit) if limit else text


def starts_at(item):
    if item.get("time"):
        try:
            return datetime.fromisoformat(f"{item['date']}T{item['time']}").replace(tzinfo=TZ)
        except (KeyError, ValueError):
            return None
    return None


def ordered_items(data, day):
    order = {ref: index for index, ref in enumerate(data["settings"].get("dayOrder", {}).get(day, []))}
    rows = [(kind + ":" + item["id"], item)
            for kind in ("event", "task") for item in data[kind + "s"] if item["date"] == day]
    return sorted(rows, key=lambda row: (order.get(row[0], len(order)), str(row[1].get("time") or "99:99")))


def clock_label(item):
    clock = one_line(item.get("time"), 16)
    end = one_line(item.get("end"), 16)
    return f"{clock}–{end}" if end else clock


def time_marker(item, now):
    if item["date"] != now.date().isoformat() or item_status(item) != "pending":
        return ""
    start = starts_at(item)
    if start is None:
        return ""
    end = starts_at({"date": item["date"], "time": item.get("end")}) or start + timedelta(minutes=1)
    if start <= now < end:
        return "▶"
    if timedelta(0) < start - now <= timedelta(hours=1):
        return "⏳"
    return ""


@dataclass(frozen=True)
class Row:
    text: str
    ref: str | None = None
    footer: str = ""


@dataclass(frozen=True)
class Section:
    title: str
    rows: tuple[Row, ...]


@dataclass(frozen=True)
class ViewModel:
    view: dict
    title: str
    sections: tuple[Section, ...] = ()
    processed_count: int = 0
    processed_summary: str = ""
    pages: int = 1
    detail_status: str = ""
    detail_important: bool = False

    def signature(self):
        return fingerprint(asdict(self))

    def visible_refs(self):
        if self.view["mode"] != "day":
            return []
        return [row.ref for section in self.sections for row in section.rows if row.ref is not None]


def labeled_title(item, limit):
    return ("★ " if item.get("important") else "") + one_line(item["title"], limit)


def day_row(ref, item, data, now, *, processed=False):
    status = item_status(item)
    children = [data["subtasks"][sid] for sid in item.get("sub", []) if sid in data["subtasks"]]
    progress = f"({sum(child['done'] for child in children)}/{len(children)})" if children else ""
    label = " ".join(filter(None, (
        STATUS[status] if processed else time_marker(item, now),
        clock_label(item), labeled_title(item, 100), progress, "[需验收]" if item.get("reviewRequired") else "",
    )))
    return Row(label, ref, one_line(item.get("location"), 36))


def deadline_rows(data, day, today):
    tasks = {item["id"]: item for item in data["tasks"]}
    rows = []
    for item in sorted(data["deadlines"], key=lambda entry: (entry["date"], entry.get("timeText", ""))):
        task = tasks.get(item.get("taskId"), {})
        if (item.get("resolved") or item_status(item) != "pending" or item_status(task) in ("done", "abandoned")
                or not item.get("showFrom", item["date"]) <= day <= item["date"]):
            continue
        remaining = (date.fromisoformat(item["date"]) - today).days
        if remaining < 0:
            when = f"已过{-remaining}天"
        else:
            when = {0: "🔥 今天", 1: "⚡ 明天"}.get(remaining, f"{remaining}天后")
        rows.append(Row(" · ".join(filter(None, (when, one_line(item.get("timeText"), 24),
                                                   labeled_title(item, 100))))))
    return rows


def day_model(data, view, now):
    day = view["date"]
    when = date.fromisoformat(day)
    title = f"{when.month}月{when.day}日 · 周{'一二三四五六日'[when.weekday()]}"
    if when == now.date():
        title += " · 今天"
    timed, untimed, processed = [], [], []
    counts = {"done": 0, "skipped": 0, "abandoned": 0}
    for ref, item in ordered_items(data, day):
        status = item_status(item)
        if status == "pending":
            (timed if item.get("time") else untimed).append(day_row(ref, item, data, now))
        else:
            counts[status] += 1
            if view["processed"]:
                processed.append(day_row(ref, item, data, now, processed=True))
    count = sum(counts.values())
    view = {**view, "processed": view["processed"] and bool(count)}
    groups = [("时间轴", timed), ("今日待办", untimed), ("临近截止", deadline_rows(data, day, now.date())),
              ("已处理", processed)]
    flattened = [(title, row) for title, rows in groups for row in rows]
    pages = max(1, (len(flattened) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(view["page"], 0), pages - 1)
    view = {**view, "page": page}
    window = flattened[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    sections = tuple(Section(title, visible) for title, _ in groups
                     if (visible := tuple(row for label, row in window if label == title)))
    summary = ""
    if count and not view["processed"]:
        breakdown = " · ".join(f"{label} {counts[key]}" for key, label in
                               (("done", "完成"), ("skipped", "不去")) if counts[key])
        summary = f"▸ 已处理 {count}" + (f"（{breakdown}）" if breakdown else "")
    return ViewModel(view, title, sections, count, summary, pages)


def week_model(data, view, now):
    first = date.fromisoformat(view["date"])
    sections = []
    for days in range(7):
        day = first + timedelta(days=days)
        entries = [item for _, item in ordered_items(data, day.isoformat()) if item_status(item) == "pending"]
        rows = [Row(" ".join(filter(None, (clock_label(item), labeled_title(item, 60))))) for item in entries[:3]]
        if len(entries) > 3:
            rows.append(Row(f"另有 {len(entries) - 3} 项"))
        heading = f"{day:%m-%d} 周{'一二三四五六日'[day.weekday()]}"
        if day == now.date():
            heading += " · 今天"
        if rows:
            sections.append(Section(heading, tuple(rows)))
    return ViewModel(view, "未来 7 天", tuple(sections))


def detail_model(data, view, item):
    status = item_status(item)
    meta = " · ".join(filter(None, (view["date"], clock_label(item), STATUS[status])))
    if item.get("reviewRequired"):
        meta += " [需验收]"
    rows = [Row(meta, footer=one_line(item.get("location"), 120))]
    children = [data["subtasks"][sid] for sid in item.get("sub", []) if sid in data["subtasks"]]
    # Reserve space for title, time, location, feedback and the delete/calendar prompt.
    remaining = 3400
    for child in children:
        if remaining < 40:
            rows.append(Row("…其余内容请在 Works 查看"))
            break
        line = ("✓ " if child["done"] else "□ ") + one_line(child["text"], min(240, remaining - 4))
        rows.append(Row(line))
        remaining -= _units(line) + 1
    else:
        if notes := item.get("notes", "").strip():
            if remaining < 40:
                rows.append(Row("…备注请在 Works 查看"))
            else:
                rows.append(Row(_clip(fit_text(notes, NOTES_CHARS, how="Works 原条目"), remaining)))
    if view["mode"] == "delete":
        rows.append(Row("删除这条安排？"))
    if view["mode"] == "calendar":
        rows.append(Row(f"{view['month']} · 选择新日期"))
    return ViewModel(view, labeled_title(item, 160), (Section("", tuple(rows)),),
                     detail_status=status, detail_important=bool(item.get("important")))


def build_view(data, view, now):
    if view["mode"] == "day":
        return day_model(data, view, now)
    if view["mode"] == "week":
        return week_model(data, view, now)
    try:
        _, item = locate(data, view["ref"])
    except WorksConflict:
        return day_model(data, day_view(view["date"]), now)
    if item["date"] != view["date"]:
        return day_model(data, day_view(view["date"]), now)
    return detail_model(data, view, item)
