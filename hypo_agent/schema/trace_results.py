from enum import StrEnum


class TraceResult(StrEnum):
    FAILED = "failed"
    BLOCKED = "blocked"
    WAITING_ASK = "waiting_ask"
    WAITING_JUDGE = "waiting_judge"
    IN_PROGRESS = "in_progress"
    DEFERRED = "deferred"
    DRY_RUN = "dry_run"
    SENT = "sent"
    RECORD_ONLY = "record_only"


TRACE_RESULT_NAMES = {
    TraceResult.FAILED: "失败",
    TraceResult.BLOCKED: "被拦下",
    TraceResult.WAITING_ASK: "等你答复",
    TraceResult.WAITING_JUDGE: "等待判断",
    TraceResult.IN_PROGRESS: "处理中",
    TraceResult.DEFERRED: "留到晚间",
    TraceResult.DRY_RUN: "演习未发",
    TraceResult.SENT: "已发出",
    TraceResult.RECORD_ONLY: "只记录",
}
