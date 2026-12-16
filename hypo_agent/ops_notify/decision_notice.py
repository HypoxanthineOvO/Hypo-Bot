"""Unified DecisionNotice contract for operations watchers.

Watchers describe the decision facts once; each channel gets its own rendering:
Telegram HTML card, WeChat plain text and a short spoken sentence. Fields are never clipped here.
"""
from hypo_agent.schema import DecisionNotice, now
from hypo_agent.shared.notices import (
    coerce_notice, notice_from_card, render_telegram, render_voice, render_wechat, voice_brief,
)

__all__ = [
    "DecisionNotice", "coerce_notice", "notice_from_card", "notice_message", "render_telegram",
    "render_voice", "render_wechat", "voice_brief",
]


def notice_message(notice: DecisionNotice, *, source, severity, topic, dedup_key, source_label=None,
                   at=None, alert=None, show_time=True) -> dict:
    """Build the keyword arguments for OpsNotifier.deliver from one DecisionNotice."""
    alert = severity == "alert" if alert is None else alert
    html, plain = render_telegram(notice, at=(at or now()) if show_time else None, alert=alert)
    return dict(severity=severity, topic=topic, dedup_key=dedup_key, html_text=html, plain_text=plain,
                source=source, source_label=source_label or notice.source or None,
                notice=notice.model_dump(mode="json"))
