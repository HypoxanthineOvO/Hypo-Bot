from copy import deepcopy
import json
from pathlib import Path
import runpy
import sqlite3

import httpx
import pytest
from fastapi.testclient import TestClient

from adapters.readonly_real import (
    WORKS_AGENDA,
    WORKS_DEADLINE_UPSERT,
    WORKS_EVENT_UPSERT,
    WORKS_LESSONS,
    WORKS_PROJECT,
    WORKS_SUBTASK_UPSERT,
    WORKS_TASK_UPSERT,
    WORKS_UNDO,
    ReadError,
)
from adapters.readonly_real.config import Settings
from adapters.readonly_real.service import make_app
from adapters.readonly_real.works import AgendaOverviewArgs, LessonsArgs, ProjectArgs, Works
from adapters.readonly_real.works_write import (
    CompleteArgs, DeadlineUpsertArgs, EventUpsertArgs, SubtaskUpsertArgs, TaskUpsertArgs, UndoArgs, read_box,
)
from hypo_agent.capability.transports import HttpTransport
from hypo_agent.schema import AgentError

TODAY = "2026-11-25"


@pytest.fixture
def upstream_store(tmp_path, monkeypatch):
    source = Path(__file__).resolve().parents[4] / "Hypo-Works"
    if not (source / "server.py").is_file():
        pytest.skip("需要本机 Hypo Works server.py")
    monkeypatch.syspath_prepend(str(source))
    store_type = runpy.run_path(str(source / "server.py"))["Store"]
    return store_type(tmp_path / "works.sqlite3", {
        "schemaVersion": 1, "settings": {"startDate": TODAY, "timezone": "Asia/Shanghai", "dayOrder": {}},
        "projects": [], "events": [], "deadlines": [], "subtasks": {},
        "tasks": [{"id": "t", "date": TODAY, "title": "运行模型基线实验甲", "done": False, "sub": [],
                   "source": "AI 写入 · Hypo-Agent", "notes": "原批注"}],
    })


@pytest.mark.parametrize("failure", [504, 503, 429, "interrupted", "deterministic"])
def test_read_call_can_reclaim_id_without_releasing_fingerprint(tmp_path, failure):
    calls = []
    server = FakeWorksServer()

    def handle(request):
        calls.append(request.method)
        if len(calls) == 1:
            if failure == 504:
                raise httpx.ReadTimeout("synthetic read timeout")
            if failure == "deterministic":
                return httpx.Response(200, json={"data": {"schemaVersion": 2}})
            return httpx.Response(503 if failure == "interrupted" else failure)
        return server(request)

    settings = Settings(works_origin="http://works.example.test", mail_archive_db_path=None)
    works = Works(settings, state_dir=tmp_path, transport=httpx.MockTransport(handle))
    ledger_path = tmp_path / "capability.sqlite3"
    api = TestClient(make_app(settings, ledger_path, works=works))
    wire = {"cap_id": "cap_read_retry", "capability_id": WORKS_AGENDA, "args": {"date": TODAY}}
    response = api.post("/call", json=wire)
    if failure == "deterministic":
        assert response.status_code == 502
        assert api.post("/call", json=wire).json() == {"error": "works_invalid_response"}
        assert calls == ["GET"]
        return
    assert response.status_code == (503 if failure == "interrupted" else failure)
    if failure == "interrupted":
        with sqlite3.connect(ledger_path) as db:
            db.execute("UPDATE calls SET state='running' WHERE cap_id=?", (wire["cap_id"],))
        api = TestClient(make_app(settings, ledger_path, works=works))
        assert api.get("/calls/cap_read_retry").json() == {"state": "unknown"}
    else:
        assert api.get("/calls/cap_read_retry").json() == {"state": "not_seen"}
    mismatch = {**wire, "args": {"date": "2026-11-26"}}
    assert api.post("/call", json=mismatch).json() == {"error": "cap_id_conflict"}
    assert api.post("/call", json=wire).status_code == 200
    assert api.get("/calls/cap_read_retry").json()["state"] == "ok"
    assert calls == ["GET", "GET"]


def test_works_skips_bad_rows_and_keeps_exact_match_and_candidate_separate(upstream_store, tmp_path, caplog):
    def handle(request):
        if request.method == "GET":
            snapshot = upstream_store.read()
            snapshot["data"]["tasks"] += [{"date": TODAY}, {"id": "missing-date"}, {"id": "bad-date", "date": "foo"}]
            return httpx.Response(200, json={**snapshot, "csrf": "fixture"})
        return httpx.Response(200, json=upstream_store.changes(json.loads(request.content)))

    works = Works(Settings(), state_dir=tmp_path, transport=httpx.MockTransport(handle))
    assert [row["id"] for row in works.plan()[1]["tasks"]] == ["t"]
    assert "reason=invalid_id_or_date section=tasks count=3" in caplog.text
    exact = works.upsert_task(TaskUpsertArgs(date=TODAY, title="运行模型基线实验甲", notes="精确合并"))
    assert exact["id"] == "t" and not exact["created"]
    with pytest.raises(ReadError, match="works_similar_match") as error:
        works.upsert_task(TaskUpsertArgs(date=TODAY, title="运行模型基线实验乙", notes="禁止覆盖"))
    assert error.value.details == {"candidate_ids": ["t"]}
    assert upstream_store.read()["data"]["tasks"][0]["notes"] == "精确合并"


async def test_core_http_consumer_exposes_works_candidate_ids(ctx, upstream_store, tmp_path):
    def handle(request):
        assert request.method == "GET" and request.url.path == "/api/state"
        return httpx.Response(200, json={**upstream_store.read(), "csrf": "fixture"})

    settings = Settings(mail_archive_db_path=None)
    works = Works(settings, state_dir=tmp_path, transport=httpx.MockTransport(handle))
    app = make_app(settings, tmp_path / "cap.sqlite3", works=works)
    cap = ctx.capability.capability("booking.lessons.create").model_copy(deep=True)
    cap.id = WORKS_TASK_UPSERT
    cap.transport.type, cap.transport.endpoint = "http", "http://readonly-real"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), trust_env=False) as http:
        with pytest.raises(AgentError, match="候选事项 ID：t"):
            await HttpTransport(http).call(cap, "cap_similar", {"date": TODAY, "title": "运行模型基线实验乙"})


@pytest.mark.parametrize("failure", ["timeout", 503])
def test_uncertain_works_write_replays_frozen_receipt_and_remains_undoable(upstream_store, tmp_path, failure):
    sent = []

    def handle(request):
        if request.method == "GET":
            return httpx.Response(200, json={**upstream_store.read(), "csrf": "fixture"})
        assert request.extensions["timeout"]["read"] == 15.0
        payload = json.loads(request.content)
        sent.append(payload)
        outcome = upstream_store.changes(payload)
        if len(sent) == 1:
            if failure == "timeout":
                raise httpx.ReadTimeout("synthetic lost receipt")
            return httpx.Response(failure)
        return httpx.Response(200, json=outcome)

    settings = Settings(mail_archive_db_path=None)
    works = Works(settings, state_dir=tmp_path, transport=httpx.MockTransport(handle))
    api = TestClient(make_app(settings, tmp_path / "cap.sqlite3", works=works))
    body = {"cap_id": "cap_write_unconfirmed", "capability_id": WORKS_TASK_UPSERT,
            "args": {"id": "t", "notes": "已写入"}}
    response = api.post("/call", json=body)
    assert response.status_code == (504 if failure == "timeout" else failure)
    assert response.json()["opId"] == body["cap_id"]
    assert api.get("/calls/cap_write_unconfirmed").json() == {"state": "unknown"}
    with pytest.raises(ReadError, match="works_undo_unconfirmed"):
        works.undo(UndoArgs(op_id=body["cap_id"]))
    assert api.post("/call", json=body).status_code == 200
    assert sent[0] == sent[1]
    works.undo(UndoArgs(op_id=body["cap_id"]))
    assert upstream_store.read()["data"]["tasks"][0]["notes"] == "原批注"


@pytest.mark.parametrize("partial", [False, True])
def test_works_conflict_is_not_cached_as_success_but_partial_receipt_can_undo(upstream_store, tmp_path, partial):
    sent = []

    def handle(request):
        if request.method == "GET":
            return httpx.Response(200, json={**upstream_store.read(), "csrf": "fixture"})
        payload = json.loads(request.content)
        sent.append(payload)
        if len(sent) == 1:
            if not partial:
                return httpx.Response(200, json={**upstream_store.read(), "opId": payload["opId"],
                                                  "applied": [], "conflicts": []})
            upstream_store.changes({"opId": "human_edit", "baseRevision": 0, "changes": [
                {"path": ["tasks", "t", "notes"], "before": {"exists": True, "value": "原批注"},
                 "after": {"exists": True, "value": "本人批注"}},
            ]})
        return httpx.Response(200, json=upstream_store.changes(payload))

    settings = Settings(mail_archive_db_path=None)
    works = Works(settings, state_dir=tmp_path, transport=httpx.MockTransport(handle))
    api = TestClient(make_app(settings, tmp_path / "cap.sqlite3", works=works))
    body = {"cap_id": "cap_write_conflict", "capability_id": WORKS_TASK_UPSERT,
            "args": {"id": "t", "notes": "AI 批注", "important": True}}
    response = api.post("/call", json=body)
    assert response.status_code == 409 and response.json()["error"] == "works_write_conflict"
    assert api.post("/call", json=body).json() == response.json() and len(sent) == 1
    if partial:
        assert response.json()["applied"] == [["tasks", "t", "important"]]
        works.undo(UndoArgs(op_id=body["cap_id"]))
        row, = upstream_store.read()["data"]["tasks"]
        assert row["notes"] == "本人批注" and not row.get("important")


class FakeWorksServer:
    def __init__(self):
        self.data = {
            "schemaVersion": 1,
            "settings": {"dayOrder": {}},
            "projects": [
                {"id": "courses", "name": "课程"},
                {"id": "table-tennis", "name": "乒乓球"},
            ],
            "subtasks": {},
            "tasks": [
                {
                    "id": "t_open_clock",
                    "title": "交学费",
                    "date": TODAY,
                    "project": "table-tennis",
                    "time": "11:00",
                    "end": "12:00",
                    "notes": "X" * 300,
                    "done": False,
                    "sub": [],
                },
                {
                    "id": "t_open_plain",
                    "title": "空白时间任务",
                    "date": TODAY,
                    "project": "table-tennis",
                    "time": "",
                    "end": "",
                    "notes": "   ",
                    "done": False,
                    "sub": [],
                },
                {
                    "id": "t_overdue",
                    "title": "昨日未完",
                    "date": "2026-11-24",
                    "project": "table-tennis",
                    "notes": "需跟进",
                    "done": False,
                    "sub": [],
                },
                {
                    "id": "t_done_false_alarm",
                    "title": "误标完成任务",
                    "date": "2026-11-24",
                    "project": "table-tennis",
                    "done": True,
                    "completedBy": "user",
                    "notes": "待复测",
                    "sub": [],
                },
                {
                    "id": "t_review",
                    "title": "需人工验收",
                    "date": TODAY,
                    "project": "table-tennis",
                    "done": False,
                    "reviewRequired": True,
                    "sub": [],
                },
                {
                    "id": "t_skipped",
                    "title": "已跳过任务",
                    "date": TODAY,
                    "project": "table-tennis",
                    "done": False,
                    "skip": True,
                    "sub": [],
                },
            ],
            "events": [
                {
                    "id": "ev_lesson",
                    "title": "乒乓球课",
                    "date": TODAY,
                    "project": "courses",
                    "time": "11:00",
                    "end": "12:00",
                    "notes": "private-lesson-note",
                    "done": False,
                }
            ],
            "deadlines": [
                {
                    "id": "dl_1",
                    "title": "提交周报",
                    "date": "2026-11-27",
                    "showFrom": TODAY,
                    "project": "courses",
                    "notes": "本周五交",
                },
                {
                    "id": "dl_done",
                    "title": "误标截止",
                    "date": "2026-11-26",
                    "showFrom": TODAY,
                    "project": "courses",
                    "resolved": True,
                    "completedBy": "ai",
                },
            ],
        }
        self.requests = {}
        self.revision = 0
        self.before_put = None

    def __call__(self, request: httpx.Request):
        assert request.url.host == "works.example.test"
        if request.url.path == "/api/projects/table-tennis":
            return httpx.Response(200, json={"id": "table-tennis", "markdown": "", "html": False})
        if request.method == "GET":
            assert request.url.path == "/api/state"
            return httpx.Response(200, json={"data": self.data, "revision": self.revision, "csrf": "fake-csrf"})
        assert request.url.path == "/api/changes" and request.method == "PUT"
        payload = json.loads(request.content)
        op_id = payload["opId"]
        if op_id in self.requests:
            return httpx.Response(200, json=self.requests[op_id][1])
        assert payload["baseRevision"] == self.revision
        if self.before_put:
            before_put, self.before_put = self.before_put, None
            before_put()
        candidate = deepcopy(self.data)
        applied = []
        for change in payload["changes"]:
            section, item_id, *fields = change["path"]
            rows = candidate[section]
            row = rows.get(item_id) if section == "subtasks" else next(
                (item for item in rows if item["id"] == item_id), None
            )
            actual = read_box(section, row, fields[0] if fields else None)
            if actual == change["after"]:
                applied.append(change["path"])
                continue
            if actual != change["before"]:
                return httpx.Response(200, json={"opId": op_id, "applied": [], "conflicts": [change]})
            if section == "subtasks":
                assert not fields
                if change["after"]["exists"]:
                    assert "id" not in change["after"]["value"]
                    rows[item_id] = deepcopy(change["after"]["value"])
                else:
                    rows.pop(item_id, None)
                applied.append(change["path"])
                continue
            if not fields:
                if row:
                    rows[rows.index(row)] = deepcopy(change["after"]["value"])
                else:
                    rows.append(deepcopy(change["after"]["value"]))
            elif fields[0] in ("$state", "$clock"):
                row.update(change["after"]["value"])
            elif change["after"]["exists"]:
                row[fields[0]] = deepcopy(change["after"]["value"])
            else:
                row.pop(fields[0], None)
            applied.append(change["path"])
        if any(sid not in candidate["subtasks"] for task in candidate["tasks"] for sid in task["sub"]):
            return httpx.Response(200, json={"opId": op_id, "applied": [], "conflicts": payload["changes"]})
        self.data = candidate
        self.revision += 1
        result = {"opId": op_id, "applied": applied, "conflicts": []}
        self.requests[op_id] = (payload, result)
        return httpx.Response(200, json=result)


@pytest.fixture
def works_env(tmp_path):
    server = FakeWorksServer()
    settings = Settings(
        works_origin="http://works.example.test",
        works_source_label="AI 写入 · Hypo-Agent",
        lesson_project_roots=["courses"],
    )
    client = Works(settings, state_dir=tmp_path, transport=httpx.MockTransport(server))
    return client, server, tmp_path


def test_agenda_overview_includes_notes_and_task_clock_without_leaking_to_lessons_or_project(works_env):
    works, _, _ = works_env
    overview = works.agenda_overview(AgendaOverviewArgs(date=TODAY, include_overdue_days=7))
    tasks = {row["id"]: row for row in overview["tasks"]}
    assert tasks["t_open_clock"]["time"] == "11:00"
    assert tasks["t_open_clock"]["end"] == "12:00"
    assert tasks["t_open_clock"]["notes"] == "X" * 240
    assert "time" not in tasks["t_open_plain"]
    assert "end" not in tasks["t_open_plain"]
    assert "notes" not in tasks["t_open_plain"]

    overdue = {row["id"]: row for row in overview["overdue_tasks"]}
    assert overdue["t_overdue"]["notes"] == "需跟进"

    events = {row["id"]: row for row in overview["events"]}
    assert events["ev_lesson"]["notes"] == "private-lesson-note"
    assert events["ev_lesson"]["time"] == "11:00"

    deadlines = {row["id"]: row for row in overview["deadlines"]}
    assert deadlines["dl_1"]["notes"] == "本周五交"

    lessons = works.lessons(LessonsArgs(date=TODAY))
    assert "notes" not in lessons["lessons"][0]
    project = works.project(ProjectArgs(project_id="table-tennis"))
    assert all("notes" not in row for row in project["recent"] + project["upcoming"])


def test_agenda_overview_hydrates_shared_subtasks_and_series(works_env):
    works, server, _ = works_env
    root = server.data["tasks"][0]
    root.update(sub=["sub_draft", "sub_review"], carriedTo="2026-11-27")
    server.data["tasks"] += [
        {**root, "id": "t_next", "origin": root["id"], "date": "2026-11-27"},
        {**root, "id": "t_abandoned", "origin": root["id"], "date": "2026-11-26", "abandoned": True},
    ]
    server.data["subtasks"] = {
        "sub_draft": {"text": "起草", "done": True},
        "sub_review": {"text": "复核", "done": False},
    }
    overview = works.agenda_overview(AgendaOverviewArgs(date_from=TODAY, date_to="2026-11-27"))
    tasks = {row["id"]: row for row in overview["tasks"]}
    for task_id in (root["id"], "t_next"):
        assert tasks[task_id]["origin"] == root["id"]
        assert tasks[task_id]["carriedTo"] == "2026-11-27"
        assert tasks[task_id]["series_dates"] == [TODAY, "2026-11-27"]
        assert tasks[task_id]["subtasks"] == [
            {"id": "sub_draft", "text": "起草", "done": True},
            {"id": "sub_review", "text": "复核", "done": False},
        ]
    assert "subtasks" not in tasks["t_open_plain"]


def test_agenda_overview_preserves_series_with_one_active_instance(works_env):
    works, server, _ = works_env
    root = server.data["tasks"][0]
    root["abandoned"] = True
    server.data["tasks"].append({**root, "id": "t_next", "origin": root["id"],
                                 "date": "2026-11-26", "abandoned": False})
    overview = works.agenda_overview(AgendaOverviewArgs(date_from=TODAY, date_to="2026-11-26"))
    tasks = {row["id"]: row for row in overview["tasks"]}
    assert tasks["t_next"]["origin"] == root["id"]
    assert tasks["t_next"]["series_dates"] == ["2026-11-26"]


def test_subtask_create_update_toggle_attach_and_undo(works_env):
    works, server, tmp_path = works_env
    api = TestClient(make_app(works.settings, tmp_path / "calls.sqlite3", works=works))
    task_id = "t_open_plain"
    response = api.post("/call", json={"cap_id": "cap_subtask_create", "capability_id": WORKS_SUBTASK_UPSERT,
                                      "args": {"task_id": task_id, "text": "  写初稿  "}})
    assert response.status_code == 200
    created = response.json()
    sid = created["id"]
    assert created["created"] is True and created["title"] == "写初稿" and sid.startswith("sub_")
    assert server.data["subtasks"][sid] == {"text": "写初稿", "done": False}
    assert server.requests[created["opId"]][0]["changes"] == [
        {"path": ["subtasks", sid], "before": {"exists": False},
         "after": {"exists": True, "value": {"text": "写初稿", "done": False}}},
        {"path": ["tasks", task_id, "sub"], "before": {"exists": True, "value": []},
         "after": {"exists": True, "value": [sid]}},
    ]
    edited = works.upsert_subtask(SubtaskUpsertArgs(task_id=task_id, sub_id=sid, text="写 skill", done=True))
    assert edited["created"] is False and server.data["subtasks"][sid] == {"text": "写 skill", "done": True}
    toggled = works.upsert_subtask(SubtaskUpsertArgs(task_id=task_id, sub_id=sid, done=False))
    assert server.data["subtasks"][sid]["done"] is False
    works.undo(UndoArgs(op_id=toggled["opId"]))
    assert server.data["subtasks"][sid]["done"] is True
    works.undo(UndoArgs(op_id=edited["opId"]))
    assert server.data["subtasks"][sid] == {"text": "写初稿", "done": False}

    attached = works.upsert_subtask(SubtaskUpsertArgs(task_id="t_review", sub_id=sid))
    assert next(row for row in server.data["tasks"] if row["id"] == "t_review")["sub"] == [sid]
    assert not works.upsert_subtask(SubtaskUpsertArgs(task_id="t_review", sub_id=sid))["applied"]
    reviewed_stage = works.upsert_subtask(SubtaskUpsertArgs(task_id=task_id, sub_id=sid, done=True))
    assert server.data["subtasks"][sid]["done"] is True
    assert next(row for row in server.data["tasks"] if row["id"] == "t_review")["done"] is False
    works.undo(UndoArgs(op_id=reviewed_stage["opId"]))
    reviewed_stage = works.upsert_subtask(SubtaskUpsertArgs(task_id="t_review", sub_id=sid, done=True))
    assert server.data["subtasks"][sid]["done"] is True
    assert next(row for row in server.data["tasks"] if row["id"] == "t_review")["done"] is False
    works.undo(UndoArgs(op_id=reviewed_stage["opId"]))
    with pytest.raises(ReadError, match="works_human_acceptance_required") as rejected:
        works.complete(CompleteArgs(id="t_review"))
    assert rejected.value.status == 409
    with pytest.raises(ReadError, match="works_human_acceptance_required") as rejected:
        works.upsert_task(TaskUpsertArgs(id="t_review", done=True))
    assert rejected.value.status == 409
    with pytest.raises(ReadError, match="works_item_inactive") as rejected:
        works.upsert_subtask(SubtaskUpsertArgs(task_id="t_skipped", sub_id=sid, done=True))
    assert rejected.value.status == 409

    works.undo(UndoArgs(op_id=attached["opId"]))
    works.undo(UndoArgs(op_id=created["opId"]))
    assert sid not in server.data["subtasks"]
    assert all(sid not in row["sub"] for row in server.data["tasks"])
    assert works.undo(UndoArgs(op_id=created["opId"]))["already_undone"] is True


@pytest.mark.parametrize("flag", ["abandoned", "skip", "reviewRequired"])
def test_subtask_completion_conflicts_with_concurrent_target_state(works_env, flag):
    works, server, _ = works_env
    task_id = "t_open_plain"
    stage = works.upsert_subtask(SubtaskUpsertArgs(task_id=task_id, text="初稿"))
    task = next(row for row in server.data["tasks"] if row["id"] == task_id)

    def change_state():
        task[flag] = True
        server.revision += 1

    server.before_put = change_state
    with pytest.raises(ReadError, match="works_write_conflict") as rejected:
        works.upsert_subtask(SubtaskUpsertArgs(task_id=task_id, sub_id=stage["id"], done=True))
    assert rejected.value.details["conflicts"] and not rejected.value.details["applied"]
    assert server.data["subtasks"][stage["id"]]["done"] is False
    assert task[flag] is True


@pytest.mark.parametrize("later_change", ["attach", "sibling"])
def test_undo_subtask_creation_after_later_links(works_env, later_change):
    works, server, _ = works_env
    task_id, other_id = "t_open_plain", "t_open_clock"
    first = works.upsert_subtask(SubtaskUpsertArgs(task_id=task_id, text="第一项"))
    sid = first["id"]
    if later_change == "attach":
        works.upsert_subtask(SubtaskUpsertArgs(task_id=other_id, sub_id=sid))
    else:
        second = works.upsert_subtask(SubtaskUpsertArgs(task_id=task_id, text="第二项"))
        third = works.upsert_subtask(SubtaskUpsertArgs(task_id=task_id, text="第三项"))

    assert works.undo(UndoArgs(op_id=first["opId"]))["already_undone"] is False
    tasks = {task["id"]: task for task in server.data["tasks"]}
    if later_change == "attach":
        assert tasks[task_id]["sub"] == []
        assert tasks[other_id]["sub"] == [sid]
        assert server.data["subtasks"][sid] == {"text": "第一项", "done": False}
    else:
        assert tasks[task_id]["sub"] == [second["id"], third["id"]]
        assert set(server.data["subtasks"]) == {second["id"], third["id"]}


@pytest.mark.parametrize("update_on_attach", [False, True])
def test_undo_last_subtask_attachment_cleans_up_undone_creation(works_env, update_on_attach):
    works, server, _ = works_env
    created = works.upsert_subtask(SubtaskUpsertArgs(task_id="t_open_plain", text="初稿"))
    sid = created["id"]
    attached = works.upsert_subtask(SubtaskUpsertArgs(
        task_id="t_open_clock", sub_id=sid, done=True if update_on_attach else None,
    ))
    assert works.undo(UndoArgs(op_id=created["opId"]))["already_undone"] is False
    assert server.data["subtasks"][sid] == {"text": "初稿", "done": update_on_attach}
    assert [row["id"] for row in server.data["tasks"] if sid in row["sub"]] == ["t_open_clock"]

    assert works.undo(UndoArgs(op_id=attached["opId"]))["already_undone"] is False
    assert all(sid not in row["sub"] for row in server.data["tasks"])
    assert sid not in server.data["subtasks"]


@pytest.mark.parametrize("user_created", [False, True])
def test_undo_last_subtask_attachment_preserves_manual_entity(works_env, user_created):
    works, server, _ = works_env
    created = None if user_created else works.upsert_subtask(
        SubtaskUpsertArgs(task_id="t_open_plain", text="初稿")
    )
    sid = "manual_stage" if user_created else created["id"]
    manual = {"text": "初稿", "done": True}
    if user_created:
        server.data["subtasks"][sid] = manual
    attached = works.upsert_subtask(SubtaskUpsertArgs(task_id="t_open_clock", sub_id=sid))
    if created is not None:
        server.data["subtasks"][sid] = manual
        assert works.undo(UndoArgs(op_id=created["opId"]))["already_undone"] is False

    assert works.undo(UndoArgs(op_id=attached["opId"]))["already_undone"] is False
    assert all(sid not in row["sub"] for row in server.data["tasks"])
    assert server.data["subtasks"][sid] == manual


@pytest.mark.parametrize("already_detached", [False, True])
def test_undo_subtask_creation_preserves_manual_progress(works_env, already_detached):
    works, server, _ = works_env
    task_id = "t_open_plain"
    first = works.upsert_subtask(SubtaskUpsertArgs(task_id=task_id, text="初稿"))
    sid = first["id"]
    manual = {"text": "人工修订", "done": True}
    server.data["subtasks"][sid] = manual
    if already_detached:
        next(row for row in server.data["tasks"] if row["id"] == task_id)["sub"].remove(sid)

    assert works.undo(UndoArgs(op_id=first["opId"]))["already_undone"] is False
    assert next(row for row in server.data["tasks"] if row["id"] == task_id)["sub"] == []
    assert server.data["subtasks"][sid] == manual


ITEM_KINDS = [
    ("tasks", "t_open_plain", TaskUpsertArgs, "done"),
    ("events", "ev_lesson", EventUpsertArgs, "done"),
    ("deadlines", "dl_1", DeadlineUpsertArgs, "resolved"),
]


@pytest.mark.parametrize("section,item_id,args,completion_field", ITEM_KINDS)
@pytest.mark.parametrize("flag", ["reviewRequired", "humanAcceptanceRequired", "abandoned", "skip"])
def test_upsert_done_conflicts_with_concurrent_acceptance_or_inactive_state(
    works_env, section, item_id, args, completion_field, flag
):
    works, server, _ = works_env
    original = next(row for row in server.data[section] if row["id"] == item_id)

    def change_state():
        original[flag] = True
        server.revision += 1

    server.before_put = change_state
    with pytest.raises(ReadError, match="works_write_conflict") as rejected:
        works.upsert(section, args(id=item_id, done=True, notes="并发时不得部分写入"))
    assert rejected.value.details["conflicts"] == 1 and not rejected.value.details["applied"]
    saved = next(row for row in server.data[section] if row["id"] == item_id)
    assert saved == original and saved[flag] is True
    assert not saved.get(completion_field) and "completedBy" not in saved


@pytest.mark.parametrize("section,item_id,args,completion_field", ITEM_KINDS)
def test_upsert_done_preserves_original_completion_attribution(works_env, section, item_id, args, completion_field):
    works, server, _ = works_env
    next(row for row in server.data[section] if row["id"] == item_id).update(
        {completion_field: True, "completedBy": "user"}
    )
    result = works.upsert(section, args(id=item_id, done=True, notes="补记"))
    assert result["applied"] and not result["conflicts"]
    saved = next(row for row in server.data[section] if row["id"] == item_id)
    assert saved[completion_field] is True and saved["completedBy"] == "user" and saved["notes"] == "补记"


def test_upsert_reopen_abandon_human_acceptance_and_undo(works_env):
    works, server, _ = works_env

    # 1. Reopen falsely done task & undo back to done=True, completedBy="user".
    reopened = works.upsert_task(TaskUpsertArgs(id="t_done_false_alarm", done=False, notes="待本人复测"))
    task = next(r for r in server.data["tasks"] if r["id"] == "t_done_false_alarm")
    assert task["done"] is False and task["completedBy"] is None and task["notes"] == "待本人复测"
    assert works.undo(UndoArgs(op_id=reopened["opId"]))["already_undone"] is False
    task = next(r for r in server.data["tasks"] if r["id"] == "t_done_false_alarm")
    assert task["done"] is True and task["completedBy"] == "user" and task["notes"] == "待复测"

    # 2. Mark task done via upsert -> sets completedBy="ai"; undo restores pending.
    completed = works.upsert_task(TaskUpsertArgs(id="t_open_plain", done=True))
    task = next(r for r in server.data["tasks"] if r["id"] == "t_open_plain")
    assert task["done"] is True and task["completedBy"] == "ai"
    works.undo(UndoArgs(op_id=completed["opId"]))
    task = next(r for r in server.data["tasks"] if r["id"] == "t_open_plain")
    assert task["done"] is False and "completedBy" not in task

    # 3. Abandon duplicate task & undo back to pending.
    abandoned = works.upsert_task(TaskUpsertArgs(id="t_overdue", abandoned=True))
    task = next(r for r in server.data["tasks"] if r["id"] == "t_overdue")
    assert task["abandoned"] is True
    works.undo(UndoArgs(op_id=abandoned["opId"]))
    task = next(r for r in server.data["tasks"] if r["id"] == "t_overdue")
    assert not task.get("abandoned")

    # 4. Deadlines: done=True -> resolved=True; done=False -> resolved=False, completedBy=None; abandoned=True -> abandoned & resolved; undo reverses.
    reopen_dl = works.upsert_deadline(DeadlineUpsertArgs(id="dl_done", done=False))
    dl_done = next(r for r in server.data["deadlines"] if r["id"] == "dl_done")
    assert dl_done["resolved"] is False and dl_done["completedBy"] is None
    works.undo(UndoArgs(op_id=reopen_dl["opId"]))
    dl_done = next(r for r in server.data["deadlines"] if r["id"] == "dl_done")
    assert dl_done["resolved"] is True and dl_done["completedBy"] == "ai"

    ab_dl = works.upsert_deadline(DeadlineUpsertArgs(id="dl_1", abandoned=True))
    dl_1 = next(r for r in server.data["deadlines"] if r["id"] == "dl_1")
    assert dl_1["abandoned"] is True and dl_1["resolved"] is True
    works.undo(UndoArgs(op_id=ab_dl["opId"]))
    dl_1 = next(r for r in server.data["deadlines"] if r["id"] == "dl_1")
    assert "abandoned" not in dl_1 and "resolved" not in dl_1

    # 5. Human-acceptance & inactive guards on done=True.
    with pytest.raises(ReadError, match="works_human_acceptance_required"):
        works.upsert_task(TaskUpsertArgs(id="t_review", done=True))
    with pytest.raises(ReadError, match="works_human_acceptance_required"):
        works.upsert_task(TaskUpsertArgs(id="t_open_plain", done=True, human_acceptance_required=True))
    with pytest.raises(ReadError, match="works_human_acceptance_required"):
        works.upsert_task(TaskUpsertArgs(date=TODAY, title="新建需验收任务", done=True, human_acceptance_required=True))
    with pytest.raises(ReadError, match="works_item_inactive"):
        works.upsert_task(TaskUpsertArgs(id="t_skipped", done=True))


@pytest.mark.parametrize("operation", ["complete", "upsert", "already_done"])
def test_task_and_linked_deadlines_complete_and_undo_as_one_operation(works_env, operation):
    client, server, _ = works_env
    task_id = "t_done_false_alarm" if operation == "already_done" else "t_open_clock"
    template = {"title": "关联截止", "date": TODAY, "showFrom": TODAY, "taskId": task_id}
    server.data["deadlines"].extend({**template, "id": f"dl_{flag}", flag: True} for flag in (
        "resolved", "abandoned", "skip", "reviewRequired", "humanAcceptanceRequired",
    ))
    server.data["deadlines"].extend([{**template, "id": "dl_linked_a", "source": "user"},
                                     {**template, "id": "dl_linked_b"}])
    original = deepcopy(server.data)
    if operation == "upsert":
        result = client.upsert_task(TaskUpsertArgs(id=task_id, done=True))
    else:
        result = client.complete(CompleteArgs(id=task_id))
    assert result["applied"] == [["tasks", task_id], ["deadlines", "dl_linked_a"], ["deadlines", "dl_linked_b"]]
    assert result["conflicts"] == 0
    for deadline in server.data["deadlines"][-2:]:
        assert deadline["resolved"] is True and deadline["completedBy"] == "ai"
        assert deadline["source"] == client.settings.works_source_label
    assert server.data["deadlines"][:-2] == original["deadlines"][:-2]

    server.data["deadlines"][-1]["notes"] = "后来手工补充"
    client.undo(UndoArgs(op_id=result["opId"]))
    assert server.data["deadlines"][:-1] == original["deadlines"][:-1]
    assert server.data["deadlines"][-1] == {**original["deadlines"][-1], "notes": "后来手工补充"}
    actual_task = next(task for task in server.data["tasks"] if task["id"] == task_id)
    original_task = next(task for task in original["tasks"] if task["id"] == task_id)
    assert read_box("tasks", actual_task) == read_box("tasks", original_task)
    assert client.undo(UndoArgs(op_id=result["opId"]))["already_undone"]


def test_linked_deadline_conflict_keeps_task_open(works_env):
    client, server, _ = works_env
    server.data["deadlines"][0]["taskId"] = "t_open_clock"
    server.before_put = lambda: server.data["deadlines"][0].update(reviewRequired=True)
    with pytest.raises(ReadError, match="works_write_conflict") as rejected:
        client.complete(CompleteArgs(id="t_open_clock"))
    assert rejected.value.details["applied"] == [] and rejected.value.details["conflicts"] == 1
    assert not server.data["tasks"][0]["done"] and not server.data["deadlines"][0].get("resolved")


def test_http_call_upsert_supports_done_and_abandoned(works_env):
    works, server, tmp_path = works_env
    api = TestClient(make_app(works.settings, tmp_path / "calls.sqlite3", works=works))

    def call(cap_id, capability_id, **args):
        return api.post("/call", json={"cap_id": cap_id, "capability_id": capability_id, "args": args})

    assert call("cap_review_reject", WORKS_TASK_UPSERT, id="t_review", done=True).status_code == 409

    reopen = call("cap_reopen_task", WORKS_TASK_UPSERT, id="t_done_false_alarm", done=False)
    assert reopen.status_code == 200
    assert next(r for r in server.data["tasks"] if r["id"] == "t_done_false_alarm")["done"] is False

    ev_done = call("cap_event_done", WORKS_EVENT_UPSERT, id="ev_lesson", done=True)
    assert ev_done.status_code == 200
    ev = next(r for r in server.data["events"] if r["id"] == "ev_lesson")
    assert ev["done"] is True and ev["completedBy"] == "ai"

    dl_ab = call("cap_dl_abandon", WORKS_DEADLINE_UPSERT, id="dl_1", abandoned=True)
    assert dl_ab.status_code == 200
    dl = next(r for r in server.data["deadlines"] if r["id"] == "dl_1")
    assert dl["abandoned"] is True and dl["resolved"] is True

    undo_res = call("cap_undo_reopen", WORKS_UNDO, op_id=reopen.json()["opId"])
    assert undo_res.status_code == 200 and undo_res.json()["already_undone"] is False
    assert next(r for r in server.data["tasks"] if r["id"] == "t_done_false_alarm")["done"] is True
