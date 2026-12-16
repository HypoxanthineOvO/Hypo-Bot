"""Durable HTTP call/status contract for the read-only adapter."""
from contextlib import closing
from email.utils import make_msgid
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
from typing import Annotated

from fastapi import FastAPI, Path as PathParam, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import Field, ValidationError

from . import (
    BILL_PAYMENTS,
    CODING_SESSIONS_LIST,
    CODING_SESSIONS_REPLY,
    LIVE_CAPABILITIES,
    MAIL_ACCOUNTS,
    MAIL_SEND,
    MAIL_SYNC,
    MAIL_ATTACHMENTS,
    MAIL_DOWNLOAD,
    MAIL_READ,
    MAIL_SEARCH,
    OPS_HOST,
    OPS_STATUS,
    OPS_STORAGE_INSPECT,
    OPS_STORAGE_MAINTAIN,
    PROACTIVE_IDLE_TASKS_LIST,
    PROACTIVE_IDLE_TASKS_REMOVE,
    PROACTIVE_IDLE_TASKS_UPSERT,
    PROACTIVE_QUOTA_LEASE_GET,
    PROACTIVE_QUOTA_LEASE_SET,
    VAULT_LIST,
    VAULT_STATUS,
    WORKS_AGENDA,
    WORKS_LESSONS,
    WORKS_PROJECT,
    WORKS_PROJECTS,
    WORKS_TASK_UPSERT,
    WORKS_SUBTASK_UPSERT,
    WORKS_EVENT_UPSERT,
    WORKS_DEADLINE_UPSERT,
    WORKS_COMPLETE,
    WORKS_UNDO,
    WORKS_SUBSCRIPTIONS,
    WORKS_WRITES,
    ReadError,
)
from .bill import Bill, BillQueryArgs
from .config import Settings, Strict
from .dsh_sessions import CodingSessionReplyArgs, CodingSessionsListArgs, DshSessions
from .idle_tasks import IdleTaskRemoveArgs, IdleTasksListArgs, IdleTasksService, IdleTaskUpsertArgs
from .mail import (
    MailAccountsArgs, MailCapability, MailDownloadArgs, MailIdArgs, MailReadArgs, MailSearchArgs, MailSendArgs, MailSyncArgs,
)
from .ops import HostStatusArgs, InspectArgs, Ops
from .quota_lease import QuotaLeaseGetArgs, QuotaLeaseService, QuotaLeaseSetArgs
from .storage_ops import StorageOps, StorageOpsInspectArgs, StorageOpsMaintainArgs
from .vault import Vault, VaultListArgs, VaultStatusArgs
from .works import AgendaOverviewArgs, LessonsArgs, ProjectArgs, ProjectsListArgs, Works
from .works_write import (
    TaskUpsertArgs, SubtaskUpsertArgs, EventUpsertArgs, DeadlineUpsertArgs, CompleteArgs, UndoArgs, SubscriptionArgs,
)

ID_PATTERN = r"^cap_[a-zA-Z0-9_-]{1,100}$"
log = logging.getLogger(__name__)
INPUT_MODELS = {
    WORKS_LESSONS: LessonsArgs, WORKS_PROJECT: ProjectArgs, WORKS_AGENDA: AgendaOverviewArgs,
    WORKS_PROJECTS: ProjectsListArgs, OPS_STATUS: InspectArgs, OPS_HOST: HostStatusArgs,
    OPS_STORAGE_INSPECT: StorageOpsInspectArgs, OPS_STORAGE_MAINTAIN: StorageOpsMaintainArgs,
    BILL_PAYMENTS: BillQueryArgs,
    WORKS_TASK_UPSERT: TaskUpsertArgs, WORKS_SUBTASK_UPSERT: SubtaskUpsertArgs, WORKS_EVENT_UPSERT: EventUpsertArgs,
    WORKS_DEADLINE_UPSERT: DeadlineUpsertArgs, WORKS_COMPLETE: CompleteArgs,
    WORKS_UNDO: UndoArgs, WORKS_SUBSCRIPTIONS: SubscriptionArgs,
    CODING_SESSIONS_LIST: CodingSessionsListArgs, CODING_SESSIONS_REPLY: CodingSessionReplyArgs,
    PROACTIVE_IDLE_TASKS_LIST: IdleTasksListArgs, PROACTIVE_IDLE_TASKS_UPSERT: IdleTaskUpsertArgs,
    PROACTIVE_IDLE_TASKS_REMOVE: IdleTaskRemoveArgs,
    PROACTIVE_QUOTA_LEASE_GET: QuotaLeaseGetArgs, PROACTIVE_QUOTA_LEASE_SET: QuotaLeaseSetArgs,
    VAULT_STATUS: VaultStatusArgs, VAULT_LIST: VaultListArgs,
    MAIL_SEARCH: MailSearchArgs, MAIL_READ: MailReadArgs, MAIL_ACCOUNTS: MailAccountsArgs,
    MAIL_SEND: MailSendArgs, MAIL_SYNC: MailSyncArgs, MAIL_ATTACHMENTS: MailIdArgs, MAIL_DOWNLOAD: MailDownloadArgs,
}


class CallRequest(Strict):
    cap_id: str = Field(pattern=ID_PATTERN)
    capability_id: str = Field(min_length=1, max_length=80)
    args: dict


def error(code, status, details=None):
    return JSONResponse({"error": code, **(details or {})},
                        status_code=status, headers={"Cache-Control": "no-store"})


class Ledger:
    def __init__(self, path: Path):
        self.path = path
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS calls (
                cap_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, state TEXT NOT NULL,
                result TEXT, failure_status INTEGER, failure_code TEXT)""")
            # An interrupted action remains unknown. A matching read can claim its ID again.
            db.execute("UPDATE calls SET state='unknown' WHERE state='running'")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=1)
        db.row_factory = sqlite3.Row
        return db

    def claim(self, cap_id, fingerprint, *, read_only, replay_works, message_id=None):
        with closing(self.connect()) as db, db:
            reservation = json.dumps({"message_id": message_id}) if message_id else None
            cursor = db.execute("INSERT OR IGNORE INTO calls VALUES(?,?,'running',?,NULL,NULL)",
                                (cap_id, fingerprint, reservation))
            if cursor.rowcount:
                return None
            if read_only or replay_works:
                retried = db.execute("""UPDATE calls SET state='running', result=NULL,
                    failure_status=NULL, failure_code=NULL WHERE cap_id=? AND fingerprint=?
                    AND (state IN ('unknown','retry') OR (? AND
                         state='failed' AND (failure_status IN (408,429) OR failure_status>=500)))""",
                    (cap_id, fingerprint, read_only)).rowcount
                if retried:
                    return None
            return db.execute("SELECT * FROM calls WHERE cap_id=?", (cap_id,)).fetchone()

    def finish(self, cap_id, *, result=None, failure: ReadError | None = None, read_only=False, retryable=False):
        payload = failure.details if failure else result
        if failure is None:
            state = "ok"
        elif retryable:
            state = "retry"
        elif read_only:
            state = "read_failed"
        else:
            state = "unknown" if failure.uncertain else "failed"
        with closing(self.connect()) as db, db:
            db.execute("UPDATE calls SET state=?, result=?, failure_status=?, failure_code=? WHERE cap_id=?",
                       (state, json.dumps(payload, ensure_ascii=False) if payload is not None else None,
                        failure.status if failure else None, failure.code if failure else None, cap_id))

    def query(self, cap_id):
        with closing(self.connect()) as db:
            row = db.execute("SELECT state,result FROM calls WHERE cap_id=?", (cap_id,)).fetchone()
        if not row or row["state"] == "retry":
            return {"state": "not_seen"}
        result = {"state": "failed" if row["state"] == "read_failed" else row["state"]}
        if row["state"] == "ok":
            result["result"] = json.loads(row["result"])
        return result


def make_app(settings: Settings, db_path: Path, *, works=None, ops=None, bill=None, dsh=None, mail=None, storage_ops=None, idle_tasks=None):
    ledger = Ledger(db_path)
    works, ops = works or Works(settings, state_dir=db_path.parent), ops or Ops(settings)
    bill_client = bill or (Bill(settings) if settings.bill_origin else None)
    quota_leases = QuotaLeaseService(settings)
    vault = Vault()
    storage = storage_ops or StorageOps(settings)
    handlers = {
        WORKS_LESSONS: works.lessons,
        WORKS_PROJECT: works.project,
        OPS_STATUS: ops.inspect,
        OPS_STORAGE_INSPECT: storage.inspect,
        OPS_STORAGE_MAINTAIN: storage.maintain,
        PROACTIVE_QUOTA_LEASE_GET: quota_leases.get,
        PROACTIVE_QUOTA_LEASE_SET: quota_leases.set,
        VAULT_STATUS: vault.status,
        VAULT_LIST: vault.list,
    }
    if hasattr(works, "agenda_overview"):
        handlers[WORKS_AGENDA] = works.agenda_overview
    if hasattr(works, "projects_list"):
        handlers[WORKS_PROJECTS] = works.projects_list
    for capability, method in {
        WORKS_TASK_UPSERT: "upsert_task", WORKS_SUBTASK_UPSERT: "upsert_subtask", WORKS_EVENT_UPSERT: "upsert_event",
        WORKS_DEADLINE_UPSERT: "upsert_deadline", WORKS_COMPLETE: "complete",
        WORKS_UNDO: "undo", WORKS_SUBSCRIPTIONS: "subscriptions",
    }.items():
        if handler := getattr(works, method, None):
            handlers[capability] = handler
    if hasattr(ops, "host_status"):
        handlers[OPS_HOST] = ops.host_status
    if bill_client is not None:
        handlers[BILL_PAYMENTS] = bill_client.query
    mail = mail or MailCapability(settings)
    if settings.mail_send and settings.mail_send.accounts:
        handlers[MAIL_SEND] = mail.send
    if settings.mail_archive_db_path or settings.mail_origin:
        handlers[MAIL_SEARCH] = mail.search
        handlers[MAIL_READ] = mail.read
        if settings.mail_origin:
            handlers.update({MAIL_ACCOUNTS: mail.accounts, MAIL_SYNC: mail.sync,
                             MAIL_ATTACHMENTS: mail.attachments, MAIL_DOWNLOAD: mail.download})
    if dsh is not None or settings.dsh_device_launch_file or settings.dsh_service_unit:
        dsh = dsh if dsh is not None else DshSessions(settings)
        handlers[CODING_SESSIONS_LIST] = dsh.list
        handlers[CODING_SESSIONS_REPLY] = dsh.reply
    if idle_tasks is not None or settings.idle_tasks_file:
        idle_tasks = idle_tasks if idle_tasks is not None else IdleTasksService(settings)
        handlers[PROACTIVE_IDLE_TASKS_LIST] = idle_tasks.list
        handlers[PROACTIVE_IDLE_TASKS_UPSERT] = idle_tasks.upsert
        handlers[PROACTIVE_IDLE_TASKS_REMOVE] = idle_tasks.remove
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.get("/health")
    def health():
        return JSONResponse({"ok": True, "capabilities": sorted(handlers)}, headers={"Cache-Control": "no-store"})

    @app.exception_handler(RequestValidationError)
    async def invalid(_request: Request, _error: RequestValidationError):
        return error("invalid_request", 422)

    @app.exception_handler(sqlite3.Error)
    async def unavailable(_request: Request, _error: sqlite3.Error):
        return error("ledger_unavailable", 503)

    @app.post("/v1/call")
    @app.post("/call")
    def call(request: CallRequest):
        handler = handlers.get(request.capability_id)
        if not handler:
            return error("unknown_read_capability", 404)
        try:
            args = INPUT_MODELS[request.capability_id].model_validate(request.args)
            canonical = json.dumps([request.capability_id, request.args], sort_keys=True,
                                   ensure_ascii=True, separators=(",", ":"), allow_nan=False)
        except (ValidationError, ValueError):
            return error("invalid_arguments", 422)
        fingerprint = hashlib.sha256(canonical.encode()).hexdigest()
        read_only = request.capability_id in LIVE_CAPABILITIES
        message_id = make_msgid(domain="hypo-agent.local") if request.capability_id == MAIL_SEND else None
        previous = ledger.claim(request.cap_id, fingerprint, read_only=read_only,
                                replay_works=request.capability_id in WORKS_WRITES, message_id=message_id)
        if previous is not None:
            if previous["fingerprint"] != fingerprint:
                return error("cap_id_conflict", 409)
            if previous["state"] == "ok":
                return JSONResponse(json.loads(previous["result"]), headers={"Cache-Control": "no-store"})
            if previous["state"] in ("failed", "read_failed"):
                details = json.loads(previous["result"]) if previous["result"] else None
                return error(previous["failure_code"], previous["failure_status"], details)
            return error(previous["state"], 409)
        try:
            if request.capability_id in WORKS_WRITES - {WORKS_UNDO} and args.op_id is None:
                args.op_id = (request.cap_id if 8 <= len(request.cap_id) <= 100 else
                              "op_" + hashlib.sha256(request.cap_id.encode()).hexdigest())
            if request.capability_id == MAIL_SEND:
                result = handler(args, message_id)
            elif request.capability_id == CODING_SESSIONS_REPLY:
                result = handler(args, request.cap_id)
            else:
                result = handler(args)
        except ReadError as exc:
            retryable = (
                (read_only or (request.capability_id in WORKS_WRITES and not exc.uncertain))
                and (exc.status in (408, 429, 503, 504)
                     or (exc.status >= 500 and exc.code not in {
                         "works_invalid_response", "works_response_too_large", "works_undo_storage_unconfigured",
                     }))
            )
            # Keep only deterministic read failures as terminal receipts.
            ledger.finish(request.cap_id, failure=exc, read_only=read_only, retryable=retryable)
            log.warning("capability_failed capability=%s reason=%s status=%d retryable=%s uncertain=%s",
                        request.capability_id, exc.code, exc.status, retryable, exc.uncertain)
            return error(exc.code, exc.status, exc.details)
        except Exception as exc:
            failure = ReadError("read_unavailable", uncertain=not read_only)
            ledger.finish(request.cap_id, failure=failure, read_only=read_only, retryable=read_only)
            log.error("capability_failed capability=%s reason=unexpected_handler_error type=%s",
                      request.capability_id, type(exc).__name__)
            return error(failure.code, failure.status)
        ledger.finish(request.cap_id, result=result)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.get("/calls/{cap_id}")
    def status(cap_id: Annotated[str, PathParam(pattern=ID_PATTERN)]):
        return JSONResponse(ledger.query(cap_id), headers={"Cache-Control": "no-store"})

    return app
