"""Local adapters for Hypo-Agent's HTTP capability contract."""

WORKS_LESSONS = "works.lessons.list"
WORKS_PROJECT = "works.projects.recent"
WORKS_AGENDA = "works.agenda.overview"
WORKS_PROJECTS = "works.projects.list"
WORKS_TASK_UPSERT = "works.tasks.upsert"
WORKS_SUBTASK_UPSERT = "works.subtasks.upsert"
WORKS_EVENT_UPSERT = "works.events.upsert"
WORKS_DEADLINE_UPSERT = "works.deadlines.upsert"
WORKS_COMPLETE = "works.items.complete"
WORKS_UNDO = "works.changes.undo"
WORKS_SUBSCRIPTIONS = "works.subscriptions.status"
WORKS_WRITES = frozenset({
    WORKS_TASK_UPSERT, WORKS_SUBTASK_UPSERT, WORKS_EVENT_UPSERT, WORKS_DEADLINE_UPSERT, WORKS_COMPLETE, WORKS_UNDO,
})
OPS_STATUS = "ops.user_service.inspect"
OPS_HOST = "ops.host.status"
OPS_STORAGE_INSPECT = "ops.storage.inspect"
OPS_STORAGE_MAINTAIN = "ops.storage.maintain"
STORAGE_OPS_CAPABILITIES = frozenset({OPS_STORAGE_INSPECT, OPS_STORAGE_MAINTAIN})
MAIL_ACCOUNTS = "mail.accounts"
MAIL_SYNC = "mail.sync"
MAIL_ATTACHMENTS = "mail.attachments"
MAIL_DOWNLOAD = "mail.download_attachment"
MAIL_SEND = "mail.send"
MAIL_SEARCH = "mail.search"
MAIL_READ = "mail.read"
BILL_PAYMENTS = "bill.payments.query"
CODING_SESSIONS_LIST = "coding.sessions.list"
CODING_SESSIONS_REPLY = "coding.sessions.reply"
VAULT_STATUS = "vault.status"
VAULT_LIST = "vault.list"
PROACTIVE_QUOTA_LEASE_GET = "proactive.quota_lease.get"
PROACTIVE_QUOTA_LEASE_SET = "proactive.quota_lease.set"
PROACTIVE_IDLE_TASKS_LIST = "proactive.idle_tasks.list"
PROACTIVE_IDLE_TASKS_UPSERT = "proactive.idle_tasks.upsert"
PROACTIVE_IDLE_TASKS_REMOVE = "proactive.idle_tasks.remove"
PROACTIVE_IDLE_TASKS_WRITES = frozenset({PROACTIVE_IDLE_TASKS_UPSERT, PROACTIVE_IDLE_TASKS_REMOVE})
CAPABILITIES = frozenset({WORKS_LESSONS, WORKS_PROJECT, OPS_STATUS, VAULT_STATUS, VAULT_LIST})
LIVE_CAPABILITIES = CAPABILITIES | frozenset({
    BILL_PAYMENTS, WORKS_AGENDA, WORKS_PROJECTS, OPS_HOST, OPS_STORAGE_INSPECT, WORKS_SUBSCRIPTIONS,
    CODING_SESSIONS_LIST, PROACTIVE_QUOTA_LEASE_GET, PROACTIVE_IDLE_TASKS_LIST, MAIL_SEARCH, MAIL_READ,
    MAIL_ACCOUNTS, MAIL_SYNC, MAIL_ATTACHMENTS, MAIL_DOWNLOAD,
})
LIVE_WRITES = (
    WORKS_WRITES
    | {MAIL_SEND, CODING_SESSIONS_REPLY, PROACTIVE_QUOTA_LEASE_SET, OPS_STORAGE_MAINTAIN}
    | PROACTIVE_IDLE_TASKS_WRITES
)
HTTP_ENDPOINT = "http://readonly-real"

from hypo_agent.proactive.works_client import ReadError
