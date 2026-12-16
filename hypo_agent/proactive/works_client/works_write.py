"""Conditional Works edits and a local operation ledger for undo and retries."""
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
import fcntl
import hashlib
import json
import logging
from pathlib import Path
import re
import sqlite3
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field, StringConstraints, field_validator, model_validator

from . import ReadError
from .config import StableId, Strict

Section = Literal["tasks", "events", "deadlines"]
OperationId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{8,100}$")]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Clock = Annotated[str, StringConstraints(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")] | Literal[""]
STATE = {"done": False, "skip": False, "abandoned": False, "reviewRequired": False, "completedBy": None}
GROUPS = {"$state": STATE, "$clock": {"time": "", "end": ""}}
DEFAULTS = {
    "tasks": {"notes": "", "important": False, "source": "user", "reviewRequired": False},
    "events": {"done": False, "skip": False, "important": False, "location": "",
               "time": "", "end": "", "notes": "", "reminders": []},
}
log = logging.getLogger(__name__)
ABSENT = {"exists": False}


def iso_day(value):
    if value is not None and date.fromisoformat(value).isoformat() != value:
        raise ValueError("use YYYY-MM-DD")
    return value


class WriteArgs(Strict):
    op_id: OperationId | None = None


class UpsertArgs(WriteArgs):
    id: StableId | None = None
    date: str | None = None
    title: Title | None = None
    project: StableId | None = None
    notes: str | None = Field(default=None, max_length=50000)
    important: bool | None = None
    human_acceptance_required: bool | None = None
    done: bool | None = None
    abandoned: bool | None = None

    @field_validator("date")
    @classmethod
    def validate_day(cls, value):
        return iso_day(value)

    @model_validator(mode="after")
    def identify(self):
        if not self.id and not (self.date and self.title):
            raise ValueError("date and title are required without id")
        return self


class TaskUpsertArgs(UpsertArgs):
    time: Clock | None = None
    end: Clock | None = None


class EventUpsertArgs(TaskUpsertArgs):
    location: str | None = Field(default=None, max_length=500)


class DeadlineUpsertArgs(UpsertArgs):
    show_from: str | None = None
    time_text: str | None = Field(default=None, max_length=40)
    task_id: StableId | None = None

    @field_validator("show_from")
    @classmethod
    def validate_start(cls, value):
        return iso_day(value)


class SubtaskUpsertArgs(WriteArgs):
    task_id: StableId
    sub_id: StableId | None = None
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)] | None = None
    done: bool | None = None

    @model_validator(mode="after")
    def identify(self):
        if self.sub_id is None and self.text is None:
            raise ValueError("sub_id or text is required")
        return self


class CompleteArgs(WriteArgs):
    section: Section = "tasks"
    id: StableId
    human_acceptance_required: bool = False


class UndoArgs(Strict):
    op_id: OperationId


class SubscriptionArgs(Strict):
    pass


def boxed(value):
    return {"exists": True, "value": value}


def read_box(section, item, field=None):
    if item is None:
        return ABSENT
    canonical = {**DEFAULTS.get(section, {}), **item}
    if field is None:
        return boxed(canonical)
    if field in GROUPS:
        return boxed({name: canonical.get(name, default) for name, default in GROUPS[field].items()})
    return boxed(canonical[field]) if field in canonical else ABSENT


def edits(section, before, after):
    path = [section, after["id"]]
    if before is None:
        return [{"path": path, "before": ABSENT, "after": read_box(section, after)}]
    fields = dict.fromkeys([*before, *after])
    fields.pop("id", None)
    if section in ("tasks", "events"):
        for group, defaults in GROUPS.items():
            for name in defaults:
                fields.pop(name, None)
            fields[group] = None
    result = []
    for name in fields:
        old, new = read_box(section, before, name), read_box(section, after, name)
        if old != new:
            result.append({"path": [*path, name], "before": old, "after": new})
    return result


def normalized(value):
    return re.sub(r"[\W_]+", "", value.casefold())


def clean_title(title, project):
    if project:
        names = sorted({project["id"], project.get("name") or project["id"]}, key=len, reverse=True)
        prefix = "|".join(re.escape(name) for name in names)
        while match := re.match(rf"^(?:{prefix})\s*[:：｜|—–-]\s*", title, re.IGNORECASE):
            remainder = title[match.end():].strip()
            if not remainder:
                raise ReadError("works_empty_title", 422)
            title = remainder
    return title


def find_match(rows, day, project_id, title, project):
    key = normalized(title)
    exact, similar = [], []
    for row in rows:
        if row["date"] != day or row.get("project") != project_id or row.get("abandoned"):
            continue
        try:
            if not isinstance(row.get("title"), str) or not row["title"].strip():
                raise ReadError("works_empty_title", 422)
            other_title = clean_title(row["title"], project)
        except ReadError:
            log.warning("works_match_skipped reason=invalid_title")
            continue
        if other_title == title:
            exact.append(row)
            continue
        other = normalized(other_title)
        score = SequenceMatcher(None, key, other).ratio() if key and other else 0
        if score == 1 or (min(len(key), len(other)) >= 5 and score >= .88):
            similar.append((score, row["id"]))
    if len(exact) > 1:
        raise ReadError("works_ambiguous_match", 409, details={"candidate_ids": [row["id"] for row in exact]})
    if exact:
        return exact[0]
    if similar:
        similar.sort(reverse=True)
        raise ReadError("works_similar_match", 409, details={"candidate_ids": [item for _, item in similar[:5]]})
    return None


def now():
    return datetime.now(timezone.utc)


class WorksWrites:
    def undo_db_path(self):
        configured = self.settings.works_undo_db_path
        if configured:
            return Path(configured).expanduser()
        if self.state_dir is not None:
            return Path(self.state_dir) / "works-undo.sqlite3"
        raise ReadError("works_undo_storage_unconfigured", 503)

    @contextmanager
    def operation_lock(self):
        ledger = self.undo_db_path()
        path = ledger.with_suffix(ledger.suffix + ".lock")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.touch(mode=0o600, exist_ok=True)
        with path.open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    @contextmanager
    def undo_db(self):
        path = self.undo_db_path()
        path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=self.settings.works_timeout_s)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("""CREATE TABLE IF NOT EXISTS operations (
                op_id TEXT PRIMARY KEY, origin TEXT NOT NULL, fingerprint TEXT NOT NULL, section TEXT NOT NULL,
                item_id TEXT NOT NULL, created INTEGER NOT NULL, before_snapshot TEXT,
                after_snapshot TEXT NOT NULL, created_at TEXT NOT NULL, payload TEXT NOT NULL,
                result TEXT, undo_payload TEXT, undone INTEGER NOT NULL DEFAULT 0)""")
            yield db

    def upsert_task(self, args):
        return self.upsert("tasks", args)

    def upsert_event(self, args):
        return self.upsert("events", args)

    def upsert_deadline(self, args):
        return self.upsert("deadlines", args)

    def upsert_subtask(self, args):
        def prepare(data, op_id):
            task = next((row for row in data["tasks"] if row["id"] == args.task_id), None)
            if task is None:
                raise ReadError("works_item_not_found", 404)
            if args.done is True and (task.get("skip") or task.get("abandoned")):
                raise ReadError("works_item_inactive", 409)
            sub_id = args.sub_id or f"sub_{hashlib.sha256(op_id.encode()).hexdigest()[:32]}"
            current = data.get("subtasks", {}).get(sub_id)
            if args.sub_id is not None and current is None:
                raise ReadError("works_subtask_not_found", 404)
            if args.sub_id is None and current is not None:
                raise ReadError("works_subtask_id_conflict", 409)
            after = {**({"done": False} if current is None else current),
                     **args.model_dump(include={"text", "done"}, exclude_none=True)}
            linked = task.get("sub", [])
            new_links = linked if sub_id in linked else [*linked, sub_id]
            changes = []
            if current != after:
                changes.append({"path": ["subtasks", sub_id], "before": read_box("subtasks", current),
                                "after": boxed(after)})
            if changes or new_links != linked:
                # A sub path makes Works reject the whole patch if any condition conflicts.
                changes.append({"path": ["tasks", task["id"], "sub"], "before": read_box("tasks", task, "sub"),
                                "after": boxed(new_links)})
                if args.done is True:
                    state_box = read_box("tasks", task, "$state")
                    changes.append({"path": ["tasks", task["id"], "$state"], "before": state_box, "after": state_box})
            return current, {"id": sub_id, "title": after["text"]}, changes

        return self._record_write("subtasks", args, prepare)

    def upsert(self, section, args):
        def prepare(data, op_id):
            values = args.model_dump(exclude_none=True, exclude={"op_id", "id"})
            for key, field in (("show_from", "showFrom"), ("time_text", "timeText"),
                               ("task_id", "taskId"), ("human_acceptance_required", "reviewRequired")):
                if key in values:
                    values[field] = values.pop(key)
            for key, field in (("project", "project"), ("task_id", "taskId")):
                if key in args.model_fields_set and getattr(args, key) is None:
                    values[field] = None

            current = next((row for row in data[section] if row["id"] == args.id), None)
            project_id = values.get("project", (current or {}).get("project"))
            project = next((row for row in data["projects"] if row["id"] == project_id), None)
            if project_id and not project:
                raise ReadError("works_project_not_found", 404)
            if args.title:
                values["title"] = clean_title(args.title, project)
            if not args.id:
                current = find_match(data[section], args.date, project_id, values["title"], project)
            if current is None:
                if not args.date or not args.title:
                    raise ReadError("works_item_not_found", 404)
                item_id = args.id or f"ai_{hashlib.sha256(op_id.encode()).hexdigest()[:32]}"
                seed = {"id": item_id, "aiOperationId": op_id}
                if section == "tasks":
                    seed.update(done=False, sub=[])
                if section == "deadlines":
                    seed["showFrom"] = args.date
            else:
                seed = current
                values["title"] = clean_title(values.get("title", current["title"]), project)
                if current.get("reviewRequired") and values.get("reviewRequired") is False:
                    raise ReadError("works_human_acceptance_required", 409)
            if values.get("done") is True:
                if values.get("reviewRequired") or (current is not None and (
                    current.get("reviewRequired") or current.get("humanAcceptanceRequired")
                )):
                    raise ReadError("works_human_acceptance_required", 409)
                if values.get("abandoned") is True or (current is not None and (
                    current.get("skip") or (current.get("abandoned") and values.get("abandoned") is not False)
                )):
                    raise ReadError("works_item_inactive", 409)
            if "done" in values:
                done_flag = values.pop("done")
                field = "resolved" if section == "deadlines" else "done"
                values[field] = done_flag
                if done_flag:
                    if not seed.get(field):
                        values["completedBy"] = "ai"
                elif current is not None:
                    values["completedBy"] = None
            if section == "deadlines" and values.get("abandoned") is True:
                values.setdefault("resolved", True)
            after = {**seed, **values, "source": self.settings.works_source_label}
            if after.get("end") and (not after.get("time") or after["end"] <= after["time"]):
                raise ReadError("works_invalid_time_range", 422)
            if section == "deadlines":
                if after["showFrom"] > after["date"]:
                    raise ReadError("works_invalid_deadline_range", 422)
                if after.get("taskId") and not any(row["id"] == after["taskId"] for row in data["tasks"]):
                    raise ReadError("works_item_not_found", 404)
            return current, after

        return self.write(section, args, prepare, atomic=args.done is True)

    def complete(self, args):
        if args.human_acceptance_required:
            raise ReadError("works_human_acceptance_required", 409)

        def prepare(data, _op_id):
            current = next((row for row in data[args.section] if row["id"] == args.id), None)
            if current is None:
                raise ReadError("works_item_not_found", 404)
            if current.get("reviewRequired") or current.get("humanAcceptanceRequired"):
                raise ReadError("works_human_acceptance_required", 409)
            if current.get("skip") or current.get("abandoned"):
                raise ReadError("works_item_inactive", 409)
            field = "resolved" if args.section == "deadlines" else "done"
            if current.get(field):
                return current, current
            return current, {**current, field: True, "completedBy": "ai", "source": self.settings.works_source_label}

        return self.write(args.section, args, prepare, atomic=True)

    def put_changes(self, payload, state):
        if not payload["changes"]:
            return {"applied": [], "conflicts": []}
        if not isinstance(state.get("csrf"), str) or type(state.get("revision")) is not int:
            raise ReadError("works_invalid_response")
        try:
            result = self.request("PUT", "/api/changes", json=payload, headers={"X-Works-CSRF": state["csrf"]})
        except ReadError as exc:
            if exc.uncertain:
                exc.details = {"opId": payload["opId"]}
            raise
        expected_paths = [change["path"] for change in payload["changes"]]
        if (result.get("opId") != payload["opId"] or not isinstance(result.get("conflicts"), list)
                or not isinstance(result.get("applied"), list)
                or any(path not in expected_paths for path in result["applied"])
                or len({tuple(path) for path in result["applied"]}) != len(result["applied"])):
            raise ReadError("works_invalid_response", uncertain=True, details={"opId": payload["opId"]})
        return result

    def write(self, section, args, prepare, *, atomic=False):
        def prepare_changes(data, op_id):
            before, after = prepare(data, op_id)
            changes = edits(section, before, after)
            if atomic and before is not None and changes:
                changes = [{"path": [section, after["id"]], "before": read_box(section, before),
                            "after": read_box(section, after)}]
            if atomic and section == "tasks" and after.get("done"):
                linked_changes = []
                for deadline in data["deadlines"]:
                    if deadline.get("taskId") != after["id"] or any(deadline.get(flag) for flag in (
                        "resolved", "abandoned", "skip", "reviewRequired", "humanAcceptanceRequired"
                    )):
                        continue
                    completed = {**deadline, "resolved": True, "completedBy": "ai",
                                 "source": self.settings.works_source_label}
                    linked_changes.append({"path": ["deadlines", deadline["id"]],
                                           "before": read_box("deadlines", deadline),
                                           "after": read_box("deadlines", completed)})
                if linked_changes and not changes:
                    # Keep the task state conditional even when an already-complete task needs no edit.
                    snapshot = read_box(section, before)
                    changes.append({"path": [section, after["id"]], "before": snapshot, "after": snapshot})
                changes.extend(linked_changes)
            return before, after, changes

        return self._record_write(section, args, prepare_changes)

    def _record_write(self, section, args, prepare):
        with self.operation_lock():
            return self._write(section, args, prepare)

    def _write(self, section, args, prepare):
        op_id = args.op_id or uuid4().hex
        if op_id.startswith("undo_"):
            raise ReadError("works_op_id_reserved", 422)
        origin = self.settings.works_origin.rstrip("/")
        fingerprint = json.dumps([origin, section, type(args).__name__,
                                  args.model_dump(exclude={"op_id"}, exclude_unset=True)],
                                 sort_keys=True, ensure_ascii=False)
        with self.undo_db() as db:
            row = db.execute("SELECT * FROM operations WHERE op_id=?", (op_id,)).fetchone()
            if row is not None:
                if row["fingerprint"] != fingerprint:
                    raise ReadError("works_op_id_conflict", 409)
                if row["result"]:
                    return self.write_result(json.loads(row["result"]), json.loads(row["payload"]))
            state, data = self.plan()
            if row is not None:
                payload = json.loads(row["payload"])
                before, after = json.loads(row["before_snapshot"]), json.loads(row["after_snapshot"])
            else:
                before, after, changes = prepare(data, op_id)
                payload = {"opId": op_id, "baseRevision": state.get("revision"), "changes": changes}
                db.execute("""INSERT INTO operations
                    (op_id,origin,fingerprint,section,item_id,created,before_snapshot,after_snapshot,created_at,payload)
                    VALUES (?,?,?,?,?,?,?,?,?,?)""", (op_id, origin, fingerprint, section, after["id"], before is None,
                        json.dumps(before), json.dumps(after), now().isoformat(), json.dumps(payload)))
        response = self.put_changes(payload, state)
        result = {"opId": op_id, "section": section, "id": after["id"], "title": after["title"],
                  "created": before is None and bool(response["applied"]), "applied": response["applied"],
                  "conflicts": len(response["conflicts"])}
        if len(response["applied"]) < len(payload["changes"]) and not result["conflicts"]:
            result["conflicts"] = len(payload["changes"])
        with self.undo_db() as db:
            db.execute("UPDATE operations SET result=? WHERE op_id=?", (json.dumps(result), op_id))
        return self.write_result(result, payload)

    @staticmethod
    def write_result(result, payload):
        conflicts = result["conflicts"] or max(0, len(payload["changes"]) - len(result["applied"]))
        if conflicts:
            raise ReadError("works_write_conflict", 409, details={
                "opId": result["opId"], "applied": result["applied"], "conflicts": conflicts,
            })
        return result

    def undo(self, args):
        with self.operation_lock():
            return self._undo(args)

    def _undo(self, args):
        with self.undo_db() as db:
            row = db.execute("SELECT * FROM operations WHERE op_id=?", (args.op_id,)).fetchone()
            if row is None or row["origin"] != self.settings.works_origin.rstrip("/"):
                raise ReadError("works_undo_not_found", 404)
            if not row["result"]:
                raise ReadError("works_undo_unconfirmed", 409, details={"opId": args.op_id})
            if row["undone"]:
                return {"opId": args.op_id, "already_undone": True}
            if now() - datetime.fromisoformat(row["created_at"]) > timedelta(hours=self.settings.works_undo_hours):
                raise ReadError("works_undo_expired", 409)

        state, data = self.plan()
        with self.undo_db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM operations WHERE op_id=?", (args.op_id,)).fetchone()
            if row["undone"]:
                return {"opId": args.op_id, "already_undone": True}
            if row["undo_payload"]:
                payload = json.loads(row["undo_payload"])
            else:
                changes = self.inverse(row, data, db)
                digest = hashlib.sha256(args.op_id.encode()).hexdigest()
                payload = {"opId": f"undo_{digest}", "baseRevision": state.get("revision"), "changes": changes}
                db.execute("UPDATE operations SET undo_payload=? WHERE op_id=?", (json.dumps(payload), args.op_id))
        response = self.put_changes(payload, state)
        expected = {tuple(change["path"]) for change in payload["changes"]}
        if response["conflicts"] or set(map(tuple, response["applied"])) != expected:
            raise ReadError("works_undo_conflict", 409, details={"opId": args.op_id, "applied": response["applied"]})
        with self.undo_db() as db:
            db.execute("UPDATE operations SET undone=1 WHERE op_id=?", (args.op_id,))
        return {"opId": args.op_id, "already_undone": False}

    def inverse(self, row, data, db):
        section, item_id = row["section"], row["item_id"]
        applied = json.loads(row["result"])["applied"]
        if not applied:
            return []
        if section == "subtasks":
            return self._inverse_subtask(row, data, applied, db)
        path = [section, item_id]
        changes = []
        current = next((item for item in data[section] if item["id"] == item_id), None)
        if row["created"] and path in applied:
            original = read_box(section, json.loads(row["after_snapshot"]))
            if not current or current.get("aiOperationId") != row["op_id"] or read_box(section, current) != original:
                raise ReadError("works_undo_conflict", 409)
            abandoned = {**current, "abandoned": True}
            if section == "deadlines":
                abandoned["resolved"] = True
            changes.append({"path": path, "before": original, "after": read_box(section, abandoned)})
        elif not row["created"] and any(applied_path[:2] == path for applied_path in applied):
            before, after = json.loads(row["before_snapshot"]), json.loads(row["after_snapshot"])
            changes.extend(self._inverse_item(path, current, before, after, applied))
        if section == "tasks":
            for change in json.loads(row["payload"])["changes"]:
                path = change["path"]
                if len(path) != 2 or path[0] != "deadlines" or path not in applied:
                    continue
                before, after = change["before"]["value"], change["after"]["value"]
                deadline = next((item for item in data["deadlines"] if item["id"] == path[1]), None)
                if deadline is None or deadline.get("taskId") != item_id:
                    raise ReadError("works_undo_conflict", 409)
                changes.extend(self._inverse_item(path, deadline, before, after, applied))
        return changes

    def _inverse_item(self, path, current, before, after, applied):
        if current is None:
            raise ReadError("works_undo_conflict", 409)
        section = path[0]
        restored = dict(current)
        for change in edits(section, before, after):
            if change["path"] not in applied and path not in applied:
                continue
            field = change["path"][-1]
            candidate = read_box(section, current, field)
            if candidate == change["before"]:
                continue
            if candidate != change["after"]:
                raise ReadError("works_undo_conflict", 409)
            for name in GROUPS[field] if field in GROUPS else (field,):
                if name in before:
                    restored[name] = before[name]
                else:
                    restored.pop(name, None)
        if restored == current:
            return []
        return [{"path": path, "before": read_box(section, current), "after": read_box(section, restored)}]

    def _inverse_subtask(self, row, data, applied, db):
        tasks = {task["id"]: task for task in data["tasks"]}
        changes = [change for change in json.loads(row["payload"])["changes"]
                   if change["path"] in applied and change["before"] != change["after"]]
        sub_id = row["item_id"]
        path = ["subtasks", sub_id]
        current = read_box("subtasks", data.get("subtasks", {}).get(sub_id))
        restored = current
        detach_from = {change["path"][1] for change in changes
                       if change["path"][0] == "tasks" and change["path"][-1] == "sub"}
        still_referenced = any(sub_id in task.get("sub", []) for task_id, task in tasks.items()
                               if task_id not in detach_from)
        inverse = []
        for task_id in detach_from:
            linked = tasks.get(task_id, {}).get("sub", [])
            if sub_id in linked:
                inverse.append({"path": ["tasks", task_id, "sub"], "before": boxed(linked),
                                "after": boxed([sid for sid in linked if sid != sub_id])})

        change = next((change for change in changes if change["path"] == path), None)
        if change is not None:
            if row["created"]:
                if not still_referenced and current == change["after"]:
                    restored = ABSENT
            elif current == change["after"]:
                restored = change["before"]
            elif current != change["before"]:
                raise ReadError("works_undo_conflict", 409)

        if (not row["created"] and detach_from and not still_referenced and restored["exists"]
                and self._matches_undone_subtask_creation(db, row["origin"], path, restored)):
            restored = ABSENT
        if restored != current:
            inverse.append({"path": path, "before": current, "after": restored})
        return inverse

    def _matches_undone_subtask_creation(self, db, origin, path, snapshot):
        creations = db.execute("""SELECT payload, result FROM operations WHERE origin=? AND section='subtasks'
            AND item_id=? AND created=1 AND undone=1""", (origin, path[1]))
        for creation in creations:
            if path not in json.loads(creation["result"])["applied"]:
                continue
            # The creation payload holds the full entity. The receipt snapshot holds only its id and title.
            if any(change["path"] == path and change["before"] == ABSENT and change["after"] == snapshot
                   for change in json.loads(creation["payload"])["changes"]):
                return True
        return False

    def subscriptions(self, _args):
        result = self.get("/api/subscriptions")
        providers = result.get("providers")
        if not isinstance(providers, list) or any(not isinstance(row, dict) for row in providers):
            raise ReadError("works_invalid_response")
        return {**result, "providers": [{**row, "stale": row.get("status") == "stale"} for row in providers]}
