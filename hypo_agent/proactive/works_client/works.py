"""Works management API transport and read views."""
from datetime import date, datetime, timedelta
import json
import logging
from zoneinfo import ZoneInfo

import httpx
from pydantic import Field, field_validator, model_validator

from . import ReadError
from .config import Settings, StableId, Strict, Teacher
from .works_write import WorksWrites

MAX_RESPONSE = 8 * 1024 * 1024
LOCAL_ZONE = ZoneInfo("Asia/Shanghai")
log = logging.getLogger(__name__)


def parse_day(value: str) -> date:
    day = date.fromisoformat(value)
    if value != day.isoformat():
        raise ValueError("use YYYY-MM-DD")
    return day


def valid_plan_row(row, section):
    if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]:
        return False
    if section == "projects":
        return True
    if not isinstance(row.get("date"), str):
        return False
    try:
        parse_day(row["date"])
    except ValueError:
        return False
    return True


class LessonsArgs(Strict):
    project_id: StableId | None = None
    date: str | None = None
    date_from: str | None = None
    date_to: str | None = None
    teacher: Teacher | None = None
    limit: int = Field(40, ge=1, le=50)

    @field_validator("date", "date_from", "date_to")
    @classmethod
    def validate_day(cls, value):
        if value is not None:
            parse_day(value)
        return value

    @model_validator(mode="after")
    def ordered_days(self):
        if self.date and not self.date_from and not self.date_to:
            self.date_from = self.date
            self.date_to = self.date
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("date_from must not follow date_to")
        return self


class AgendaOverviewArgs(Strict):
    date: str | None = None
    date_from: str | None = None
    date_to: str | None = None
    include_overdue_days: int = Field(7, ge=0, le=30)
    include_done: bool = True
    limit: int = Field(60, ge=1, le=120)

    @field_validator("date", "date_from", "date_to")
    @classmethod
    def validate_day(cls, value):
        if value is not None:
            parse_day(value)
        return value

    @model_validator(mode="after")
    def ordered_days(self):
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("date_from must not follow date_to")
        return self


class ProjectsListArgs(Strict):
    include_empty: bool = True
    limit: int = Field(50, ge=1, le=100)


class ProjectArgs(Strict):
    project_id: StableId
    limit: int = Field(5, ge=1, le=10)


def descendants(projects, roots):
    selected = set(roots)
    while True:
        extended = selected | {p["id"] for p in projects if p.get("parent") in selected}
        if extended == selected:
            return selected
        selected = extended


def field_text(record, field, limit=200):
    value = record.get(field)
    return value[:limit] if isinstance(value, str) else None


def item_status(record):
    return ("abandoned" if record.get("abandoned") else "skipped" if record.get("skip") else
            "done" if record.get("done") or record.get("resolved") else "pending")


def item_view(record):
    return {"id": record["id"], "project_id": record.get("project"), "date": record["date"],
            "title": field_text(record, "title"), "status": item_status(record)}


def task_series_dates(tasks):
    series = {}
    for task in tasks:
        series.setdefault(task.get("origin") or task["id"], []).append(task)
    return {root: sorted({task["date"] for task in instances if not task.get("abandoned")})
            for root, instances in series.items() if len(instances) > 1}


def task_details(task, subtasks, series_dates):
    details = {key: task[key] for key in ("origin", "carriedTo") if key in task}
    if linked := task.get("sub"):
        details["subtasks"] = [{"id": sid, "text": subtasks[sid]["text"], "done": subtasks[sid]["done"]}
                               for sid in linked if sid in subtasks]
    root = task.get("origin") or task["id"]
    if root in series_dates:
        details.update(origin=root, series_dates=series_dates[root])
    return details


class Works(WorksWrites):
    def __init__(self, settings: Settings, *, transport=None, state_dir=None):
        self.settings, self.transport = settings, transport
        self.state_dir = state_dir

    def request(self, method, path, **kwargs):
        writing = method == "PUT"
        timeout = self.settings.works_write_timeout_s if writing else self.settings.works_timeout_s
        try:
            with httpx.Client(base_url=self.settings.works_origin, trust_env=False, follow_redirects=False,
                              transport=self.transport, timeout=timeout) as http:
                with http.stream(method, path, **kwargs) as response:
                    if response.status_code in (401, 403):
                        raise ReadError("works_access_denied", 403)
                    if response.status_code == 404:
                        raise ReadError("works_not_found", 404)
                    if writing and response.status_code == 409:
                        raise ReadError("works_write_conflict", 409)
                    if writing and response.status_code == 400:
                        raise ReadError("works_write_rejected", 400)
                    response.raise_for_status()
                    body = bytearray()
                    for chunk in response.iter_bytes(chunk_size=65536):
                        body.extend(chunk)
                        if len(body) > MAX_RESPONSE:
                            raise ReadError("works_response_too_large", uncertain=writing)
            result = json.loads(body)
        except httpx.TimeoutException:
            raise ReadError("works_timeout", 504, uncertain=writing) from None
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise ReadError("works_unavailable", status if status >= 400 else 502,
                            uncertain=writing and status >= 500) from None
        except httpx.TransportError:
            raise ReadError("works_unavailable", uncertain=writing) from None
        except (ValueError, UnicodeError):
            raise ReadError("works_invalid_response", uncertain=writing) from None
        if not isinstance(result, dict):
            raise ReadError("works_invalid_response", uncertain=writing)
        return result

    def get(self, path):
        return self.request("GET", path)

    def plan(self):
        state = self.get("/api/state")
        data = state.get("data")
        if not isinstance(data, dict) or data.get("schemaVersion") != 1:
            raise ReadError("works_invalid_response")
        data = dict(data)
        for section in ("projects", "events", "tasks", "deadlines"):
            rows = data.get(section)
            if not isinstance(rows, list):
                raise ReadError("works_invalid_response")
            valid = [row for row in rows if valid_plan_row(row, section)]
            if len(valid) != len(rows):
                log.warning("works_rows_skipped reason=invalid_id_or_date section=%s count=%d",
                            section, len(rows) - len(valid))
            data[section] = valid
        return state, data

    def lessons(self, args: LessonsArgs):
        _, data = self.plan()
        projects = data["projects"]
        known = {p["id"] for p in projects}
        roots = known.intersection(self.settings.lesson_project_roots)
        if not roots:
            raise ReadError("works_lesson_roots_missing")
        selected = descendants(projects, roots)
        if args.project_id is not None:
            if args.project_id not in known:
                raise ReadError("works_project_not_found", 404)
            selected &= descendants(projects, [args.project_id])
        rows = []
        teacher_unknown = 0
        for event in data["events"]:
            day = event["date"]
            if (event.get("project") not in selected or (args.date_from and day < args.date_from)
                    or (args.date_to and day > args.date_to)):
                continue
            teacher = field_text(event, "teacher", 100) or self.settings.teacher_by_event.get(event["id"])
            teacher = teacher.strip() if teacher else None
            if not teacher:
                teacher_unknown += 1
            if args.teacher and (not teacher or teacher.casefold() != args.teacher.casefold()):
                continue
            rows.append({**item_view(event), "time": field_text(event, "time", 5),
                         "end": field_text(event, "end", 5), "teacher": teacher})
        rows.sort(key=lambda row: (row["date"], row["time"] or "99:99", row["id"]))
        return {"source": "works_agenda", "timezone": "Asia/Shanghai", "lessons": rows[:args.limit],
                "total": len(rows), "teacher_unknown": teacher_unknown, "truncated": len(rows) > args.limit}

    def project(self, args: ProjectArgs):
        state, data = self.plan()
        project = next((p for p in data["projects"] if p["id"] == args.project_id), None)
        if project is None:
            raise ReadError("works_project_not_found", 404)
        page = self.get("/api/projects/" + args.project_id)
        if page.get("id") != args.project_id:
            raise ReadError("works_invalid_response")
        rows = [(kind, row) for kind in ("tasks", "events", "deadlines") for row in data[kind]
                if row.get("project") == args.project_id]
        today = datetime.now(LOCAL_ZONE).date().isoformat()
        recent = sorted(((kind, row) for kind, row in rows if row["date"] <= today),
                        key=lambda item: (item[1]["date"], item[1].get("time") or "", item[1]["id"]), reverse=True)
        upcoming = sorted(((kind, row) for kind, row in rows if row["date"] > today and item_status(row) == "pending"),
                          key=lambda item: (item[1]["date"], item[1].get("time") or "99:99", item[1]["id"]))
        return {"source": "works_plan_not_execution", "project_id": args.project_id,
                "name": field_text(project, "name"), "as_of": today, "plan_updated_at": field_text(state, "updatedAt", 40),
                "has_readme": bool(page.get("markdown")), "has_board": page.get("html") is True,
                "counts": {kind: sum(k == kind for k, _ in rows) for kind in ("tasks", "events", "deadlines")},
                "recent": [dict(item_view(row), kind=kind) for kind, row in recent[:args.limit]],
                "upcoming": [dict(item_view(row), kind=kind) for kind, row in upcoming[:args.limit]]}

    def agenda_overview(self, args: AgendaOverviewArgs):
        state, data = self.plan()
        today = datetime.now(LOCAL_ZONE).date()
        if args.date_from or args.date_to:
            start = parse_day(args.date_from) if args.date_from else parse_day(args.date_to)
            end = parse_day(args.date_to) if args.date_to else start + timedelta(days=1)
        elif args.date:
            start = parse_day(args.date)
            end = start
        else:
            start = today
            end = today + timedelta(days=1)
        start_iso, end_iso = start.isoformat(), end.isoformat()
        overdue_floor = (start - timedelta(days=args.include_overdue_days)).isoformat()
        deadline_horizon = (end + timedelta(days=7)).isoformat()
        project_names = {p["id"]: field_text(p, "name", 100) for p in data["projects"]}
        subtasks = data.get("subtasks", {})
        series_dates = task_series_dates(data["tasks"])

        def enrich(row, *, include_time=False):
            view = item_view(row)
            view["project_name"] = project_names.get(view["project_id"])
            notes = field_text(row, "notes", 240)
            if notes and notes.strip():
                view["notes"] = notes
            time_val = field_text(row, "time", 5)
            end_val = field_text(row, "end", 5)
            if include_time:
                view["time"] = time_val
                view["end"] = end_val
                teacher = field_text(row, "teacher", 100) or self.settings.teacher_by_event.get(row["id"])
                if teacher and teacher.strip():
                    view["teacher"] = teacher.strip()
            else:
                if time_val and time_val.strip():
                    view["time"] = time_val
                if end_val and end_val.strip():
                    view["end"] = end_val
            return view

        def visible(status):
            return args.include_done or status == "pending"

        events = []
        for row in data["events"]:
            day = row["date"]
            if not (start_iso <= day <= end_iso):
                continue
            view = enrich(row, include_time=True)
            if visible(view["status"]):
                events.append(view)
        events.sort(key=lambda r: (r["date"], r["time"] or "99:99", r["id"]))

        tasks = []
        overdue_tasks = []
        for row in data["tasks"]:
            day = row["date"]
            if start_iso <= day <= end_iso:
                if visible(item_status(row)):
                    tasks.append({**enrich(row), **task_details(row, subtasks, series_dates)})
            elif args.include_overdue_days > 0 and overdue_floor <= day < start_iso and item_status(row) == "pending":
                overdue_tasks.append({**enrich(row), **task_details(row, subtasks, series_dates)})
        tasks.sort(key=lambda r: (r["date"], r["status"] != "pending", r["id"]))
        overdue_tasks.sort(key=lambda r: (r["date"], r["id"]), reverse=True)

        deadlines = []
        for row in data["deadlines"]:
            day = row["date"]
            view = enrich(row)
            if start_iso <= day <= end_iso:
                if visible(view["status"]):
                    deadlines.append(view)
            elif end_iso < day <= deadline_horizon and view["status"] == "pending":
                deadlines.append(view)
            elif args.include_overdue_days > 0 and overdue_floor <= day < start_iso and view["status"] == "pending":
                view["overdue"] = True
                deadlines.append(view)
        deadlines.sort(key=lambda r: (r["date"], r["status"] != "pending", r["id"]))

        return {
            "source": "works_agenda_overview",
            "timezone": "Asia/Shanghai",
            "as_of": today.isoformat(),
            "date_from": start_iso,
            "date_to": end_iso,
            "plan_updated_at": field_text(state, "updatedAt", 40),
            "events": events[:args.limit],
            "tasks": tasks[:args.limit],
            "overdue_tasks": overdue_tasks[:args.limit],
            "deadlines": deadlines[:args.limit],
            "counts": {
                "events": len(events),
                "tasks": len(tasks),
                "overdue_tasks": len(overdue_tasks),
                "deadlines": len(deadlines),
            },
        }

    def projects_list(self, args: ProjectsListArgs):
        state, data = self.plan()
        today = datetime.now(LOCAL_ZONE).date().isoformat()
        pending_tasks: dict[str, int] = {}
        pending_events: dict[str, int] = {}
        pending_deadlines: dict[str, int] = {}
        for row in data["tasks"]:
            if item_status(row) == "pending" and (pid := row.get("project")):
                pending_tasks[pid] = pending_tasks.get(pid, 0) + 1
        for row in data["events"]:
            if item_status(row) == "pending" and row["date"] >= today and (pid := row.get("project")):
                pending_events[pid] = pending_events.get(pid, 0) + 1
        for row in data["deadlines"]:
            if item_status(row) == "pending" and (pid := row.get("project")):
                pending_deadlines[pid] = pending_deadlines.get(pid, 0) + 1
        rows = []
        for proj in data["projects"]:
            pid = proj["id"]
            pt = pending_tasks.get(pid, 0)
            pe = pending_events.get(pid, 0)
            pd = pending_deadlines.get(pid, 0)
            if not args.include_empty and not (pt or pe or pd):
                continue
            rows.append({
                "id": pid,
                "name": field_text(proj, "name", 100),
                "parent": proj.get("parent") if isinstance(proj.get("parent"), str) else None,
                "pending_tasks": pt,
                "pending_events": pe,
                "pending_deadlines": pd,
            })
        rows.sort(key=lambda r: (-(r["pending_deadlines"] + r["pending_tasks"] + r["pending_events"]), r["id"]))
        return {
            "source": "works_projects_list",
            "as_of": today,
            "plan_updated_at": field_text(state, "updatedAt", 40),
            "projects": rows[:args.limit],
            "total": len(rows),
        }
