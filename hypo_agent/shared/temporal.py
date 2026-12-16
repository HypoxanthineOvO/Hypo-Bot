"""Evaluate observations against one clock for archival recall and context."""
from datetime import timedelta

from hypo_agent.timezones import get_timezone

DEFAULT_STATE_AGE = timedelta(days=30)
STATE_KINDS = frozenset({"ephemeral_state", "status_snapshot"})
PROGRESS_TYPES = frozenset({"project_progress", "current_state", "项目进展"})
STALE_HINTS = {
    "superseded": "已有替代记录，仅供查历史。回答现状前请查一手来源。",
    "expired": "记录已过有效期。回答现状前请查一手来源。",
    "aged": "状态快照已达 30 天。回答现状前请查一手来源。",
    "future": "观察时间晚于查询时间。请核对一手来源。",
    "undated": "状态快照缺少观察时间。回答现状前请查一手来源。",
}


def temporal_kind(record, fallback=None):
    return record.temporal_kind or fallback or ("status_snapshot" if record.expires_at else "unclassified")


def assess(record, now, *, fallback_kind=None, observed_at=None, superseded=False):
    kind = temporal_kind(record, fallback_kind)
    as_of = record.as_of or observed_at
    age = (now - as_of) if as_of else None
    expires = record.expires_at
    reason = None
    if superseded:
        reason = "superseded"
    elif age is not None and age < timedelta(0) and (record.as_of is not None or kind in STATE_KINDS):
        reason = "future"
    elif expires is not None and now >= expires:
        reason = "expired"
    elif kind in STATE_KINDS:
        if age is None:
            reason = "undated"
        elif expires is None and age >= DEFAULT_STATE_AGE:
            reason = "aged"
    if reason:
        hint = STALE_HINTS[reason]
    elif kind in STATE_KINDS:
        hint = "这是当时的状态快照。回答现状前请查一手来源。"
    elif kind == "stable_fact":
        hint = "已标为长期事实。涉及时效的细节仍须核对。"
    else:
        hint = "档案未标明事实类型。回答现状前请查一手来源。"
    return {"temporal_kind": kind, "as_of": as_of, "expires_at": expires, "stale": reason is not None,
            "age_days": max(age.days, 0) if age is not None else None, "reason": reason, "freshness_hint": hint}


def context_fact(text, freshness, *, zone=None):
    if not text or freshness["stale"]:
        return ""
    if freshness["temporal_kind"] in STATE_KINDS:
        date = freshness["as_of"].astimezone(zone or get_timezone()).date()
        return f"状态快照（{date.year}年{date.month}月{date.day}日）：{text}"
    return text
