from datetime import datetime
from zoneinfo import ZoneInfo

from hypo_agent.proactive.pulse import works_signals


class FakeWorks:
    def __init__(self, plan_data):
        self._plan_data = plan_data

    def plan(self):
        return 1, self._plan_data

    def get(self, path):
        raise AssertionError(f"unexpected get({path})")


AT = datetime(2026, 11, 24, 21, 30, tzinfo=ZoneInfo("Asia/Shanghai"))


def test_works_signals_includes_notes_and_recent_unfinished_items():
    long_note = "A" * 350
    works = FakeWorks({
        "projects": [{"id": "cryo", "name": "低温", "parent": None}],
        "tasks": [
            {"id": "t_today", "date": "2026-11-24", "title": "今日任务", "project": "cryo", "done": False, "notes": long_note},
            {"id": "t_yest_open", "date": "2026-11-23", "title": "昨日未完成", "project": "cryo", "done": False, "notes": "待发"},
            {"id": "t_yest_done", "date": "2026-11-23", "title": "昨日已完成", "project": "cryo", "done": True, "notes": "已完成"},
            {"id": "t_old_open", "date": "2026-11-10", "title": "十多天前未完成", "project": "cryo", "done": False},
        ],
        "events": [
            {"id": "e_tmrw", "date": "2026-11-25", "title": "明天日程", "project": "cryo", "done": False, "notes": "  "},
            {"id": "e_yest", "date": "2026-11-23", "title": "昨天日程", "project": "cryo", "done": False},
        ],
        "deadlines": [
            {"id": "d_past_open", "date": "2026-11-20", "title": "近七天未完成截止", "project": "cryo", "done": False, "notes": "补交"},
        ],
    })

    agenda = works_signals(works, AT, include_devices=False)

    tasks_by_id = {row["id"]: row for row in agenda["tasks"]}
    assert set(tasks_by_id) == {"t_today", "t_yest_open"}
    assert len(tasks_by_id["t_today"]["notes"]) == 350
    assert tasks_by_id["t_yest_open"]["notes"] == "待发"

    events_by_id = {row["id"]: row for row in agenda["events"]}
    assert set(events_by_id) == {"e_tmrw"}
    assert "notes" not in events_by_id["e_tmrw"]

    deadlines_by_id = {row["id"]: row for row in agenda["deadlines"]}
    assert set(deadlines_by_id) == {"d_past_open"}
    assert deadlines_by_id["d_past_open"]["notes"] == "补交"


def test_works_signals_includes_open_items_within_14_day_horizon():
    works = FakeWorks({
        "projects": [{"id": "table-tennis", "name": "乒乓球", "parent": None}],
        "tasks": [
            {"id": "t_tmrw_done", "date": "2026-11-25", "title": "明日已完成", "done": True},
            {"id": "t_future5_open", "date": "2026-11-29", "title": "五天后待办", "project": "table-tennis", "done": False},
            {"id": "t_future14_open", "date": "2026-12-08", "title": "十四天后待办", "done": False},
            {"id": "t_future5_done", "date": "2026-11-29", "title": "五天后已完成", "done": True},
            {"id": "t_future5_abandoned", "date": "2026-11-29", "title": "五天后已废弃", "abandoned": True},
            {"id": "t_future5_skipped", "date": "2026-11-29", "title": "五天后已跳过", "skip": True},
            {"id": "t_future15_open", "date": "2026-12-09", "title": "十五天后待办", "done": False},
        ],
        "events": [
            {"id": "e_future6_open", "date": "2026-11-30", "title": "六天后日程", "done": False},
            {"id": "e_future6_done", "date": "2026-11-30", "title": "六天后已完日程", "done": True},
            {"id": "e_future15_open", "date": "2026-12-09", "title": "十五天后日程", "done": False},
        ],
        "deadlines": [
            {"id": "d_future10_open", "date": "2026-12-04", "title": "十天后截止", "resolved": False},
            {"id": "d_future10_resolved", "date": "2026-12-04", "title": "十天后已解决", "resolved": True},
            {"id": "d_future15_open", "date": "2026-12-09", "title": "十五天后截止", "resolved": False},
        ],
    })

    agenda = works_signals(works, AT, include_devices=False)

    assert {row["id"] for row in agenda["tasks"]} == {"t_tmrw_done", "t_future5_open", "t_future14_open"}
    assert {row["id"] for row in agenda["events"]} == {"e_future6_open"}
    assert {row["id"] for row in agenda["deadlines"]} == {"d_future10_open"}
