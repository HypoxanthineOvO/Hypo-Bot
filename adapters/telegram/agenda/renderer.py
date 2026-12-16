"""Render the same agenda content as rich blocks, compact HTML and archive text."""
import calendar
from dataclasses import dataclass
from datetime import date, timedelta
from html import escape

from .viewmodel import Row, Section, ViewModel, clock_label, day_view, labeled_title, one_line, starts_at
from .works_client import fingerprint, locate


@dataclass(frozen=True)
class Presentation:
    rich_message: dict
    html: str
    plain: str
    reply_markup: dict


def compose(model, keyboard, *, rich=True, button=None, notice=""):
    blocks, plain, html = [], [], []

    def line(text, kind="paragraph", *, size=None, ref=None, prefix=""):
        block = {"type": kind, "text": text}
        if size is not None:
            block["size"] = size
        if ref is not None and rich and button is not None:
            block["text"] = [text + "  ", {"type": "button", "button": {**button(ref), "style": "link"}}]
        blocks.append(block)
        plain.append(text)
        safe = escape(prefix + text)
        html.append(f"<b>{safe}</b>" if size else safe)

    line(model.title, "heading", size=3)
    if notice:
        line(notice, "footer")
    index = 0
    for section in model.sections:
        if section.title:
            line(section.title, "heading", size=5)
        for row in section.rows:
            prefix = ""
            if button is not None and row.ref is not None and not rich:
                index += 1
                prefix = f"{index}. "
            line(row.text, ref=row.ref, prefix=prefix)
            if row.footer:
                line("　📍 " + row.footer, "footer")
    if model.processed_summary:
        line(model.processed_summary, "footer")
    if not model.sections and not model.processed_summary:
        line("没有安排")
    if index:
        html.append("回复卡片发送「详情 1」可查看第 1 项，其他项使用对应编号。")
    return Presentation({"blocks": blocks, "skip_entity_detection": True},
                        "\n".join(html), "\n".join(plain), {"inline_keyboard": keyboard})


def mutation(ref, item, revision, operation):
    return {"type": "mutate", "ref": ref, "expected": fingerprint(item),
            "revision": revision, "operation": operation}


def render(model, state, issue, now, *, rich=True, notice=""):
    view = model.view
    day = date.fromisoformat(view["date"])
    today = now.date()

    def navigate(label, target):
        return issue(label, {"type": "view", "view": target})

    def detail_view(ref):
        return {"mode": "detail", "date": view["date"], "ref": ref, "back": view}

    def open_item(ref):
        return navigate("详情", detail_view(ref))

    if view["mode"] == "day":
        keyboard = [
            [navigate("‹ 前一天", day_view(day - timedelta(days=1))),
             navigate("今天", day_view(today)),
             navigate("后一天›", day_view(day + timedelta(days=1)))],
            [navigate("未来 7 天", {"mode": "week", "date": today.isoformat(), "back": view})],
        ]
        if model.processed_count:
            label = f"已处理({model.processed_count})" + ("▴" if view["processed"] else "▾")
            keyboard[1].append(navigate(label, day_view(day, processed=not view["processed"])))
        keyboard[1].append(navigate("刷新", view))
        if model.pages > 1:
            page = view["page"]
            keyboard.append([
                navigate("‹ 上一页", {**view, "page": page - 1}) if page else issue("·", {"type": "noop"}),
                issue(f"{page + 1}/{model.pages}", {"type": "noop"}),
                navigate("下一页 ›", {**view, "page": page + 1})
                if page + 1 < model.pages else issue("·", {"type": "noop"}),
            ])
        if not rich:
            for index, ref in enumerate(model.visible_refs()):
                issue("", {"type": "view", "view": detail_view(ref), "number": index})
        return compose(model, keyboard, rich=rich, button=open_item, notice=notice)

    if view["mode"] == "week":
        dates = [day + timedelta(days=i) for i in range(7)]
        buttons = [navigate("今天" if value == today else f"{value:%m-%d}", day_view(value)) for value in dates]
        back = view.get("back", day_view(day))
        keyboard = [buttons[:4], buttons[4:], [navigate("← 返回", back), navigate("刷新", view)]]
        return compose(model, keyboard, rich=rich, notice=notice)

    kind, item = locate(state.data, view["ref"])
    status = model.detail_status
    detail = {"mode": "detail", "date": view["date"], "ref": view["ref"], "back": view["back"]}

    def change(label, action, **fields):
        return issue(label, {**mutation(view["ref"], item, state.revision, {"action": action, **fields}),
                             "view": detail})

    def move(label, target):
        return change(label, "move", date=target.isoformat())

    important = "取消重要" if model.detail_important else "★ 重要"
    back = navigate("← 返回当天", view["back"])
    if view["mode"] == "calendar":
        selected = date.fromisoformat(view["month"] + "-01")
        prior = (selected - timedelta(days=1)).strftime("%Y-%m")
        later = (selected.replace(day=28) + timedelta(days=4)).strftime("%Y-%m")
        keyboard = [[navigate("‹ 上月", {**view, "month": prior}), navigate("下月 ›", {**view, "month": later})]]
        for week in calendar.Calendar().monthdayscalendar(selected.year, selected.month):
            keyboard.append([move(str(value), selected.replace(day=value)) if value else issue("·", {"type": "noop"})
                             for value in week])
        keyboard.append([navigate("← 返回事项", detail)])
    elif view["mode"] == "delete":
        keyboard = [[change("确认删除", "delete", confirmed=True), navigate("取消", detail)]]
    elif view["mode"] == "more":
        keyboard = [
            [change(important, "important", value=not model.detail_important),
             navigate("删除这条安排", {**detail, "mode": "delete"})],
            [back, navigate("← 返回事项", detail)],
        ]
    else:
        actions = []
        if status in ("pending", "done"):
            actions.append(change("✓ 标为已完成" if status == "pending" else "↶ 撤销完成",
                                  "done", value=status == "pending"))
        if kind == "event" and status in ("pending", "done"):
            actions.append(change("⊘ 本次不去", "attendance", value=True))
        else:
            if kind == "event" and status == "skipped":
                actions.append(change("恢复参加", "attendance", value=False))
            actions.append(change(important, "important", value=not model.detail_important))
        keyboard = [
            actions,
            [move("→ 推到明天", today + timedelta(days=1)), move("→ 推到后天", today + timedelta(days=2)),
             navigate("📅 选日期", {**detail, "mode": "calendar", "month": view["date"][:7]})],
            [back, navigate("⋯ 更多", {**detail, "mode": "more"})],
        ]
    return compose(model, keyboard, rich=rich, notice=notice)


def render_reminder(ref, item, revision, issue, now, *, snoozed=False):
    seconds = (starts_at(item) - now).total_seconds()
    minutes = (max(0, int(seconds)) + 59) // 60
    heading = f"{minutes} 分钟后" if minutes else "日程提醒"
    title = f"⏰ {'稍后提醒' if snoozed else heading} · {clock_label(item)}"
    row = Row(labeled_title(item, 160), footer=one_line(item.get("location"), 120))
    summary = {"title": title, "text": row.text, "footer": row.footer}
    kind = ref.split(":", 1)[0]

    def action(label, name, **fields):
        return issue(label, {**mutation(ref, item, revision, {"action": name, **fields}),
                             "reminder": summary})

    keyboard = [[
        action("✓ 已完成", "done", value=True),
        action("⏳ 15分后再提醒", "snooze"),
        action("⊘ 不去了", "attendance", value=True) if kind == "event"
        else action("→ 推到明天", "tomorrow"),
    ]]
    return compose(ViewModel({}, title, (Section("", (row,)),)), keyboard)


def closed_reminder(summary, notice):
    row = Row(summary["text"], footer=summary["footer"])
    return compose(ViewModel({}, summary["title"], (Section("", (row,)),)), [], notice=notice)
