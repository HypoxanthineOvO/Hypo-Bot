"""Render a DecisionNotice for each owner channel without clipping individual fields.

Length control belongs to the channel transport (for example Telegram's 4096 UTF-16 chunking);
these renderers only arrange and escape the facts.
"""
from html import escape
import re

from hypo_agent.schema.notices import DecisionNotice

_FOOTER_TIME = re.compile(r"\s·\s\d{2}-\d{2}\s\d{2}:\d{2}$")
_BULLET = re.compile(r"^[•\-*·]\s*")
_SUGGESTION = re.compile(r"^建议\s*[:：]\s*")
_ALERT_MARK = re.compile(r"^(?:⚠\ufe0f?|[❓⏳✅])\s*")
_URL = re.compile(r"https?://\S+")
_SPOKEN_STRIP = re.compile(r"[<>《》\[\]{}`*_#|·•]")
_END = ("。", "！", "？", "…", ".", "!", "?")


def _line(value) -> str:
    return " ".join(str(value or "").split())


def _sentence(value) -> str:
    text = _line(value)
    return text if not text or text.endswith(_END) else text + "。"


def coerce_notice(value) -> DecisionNotice | None:
    if value is None or isinstance(value, DecisionNotice):
        return value
    if isinstance(value, dict):
        return DecisionNotice.model_validate(value)
    raise TypeError("通知决策信息必须是 DecisionNotice 或映射")


def _labelled(notice: DecisionNotice) -> list[str]:
    return [f"{label}：{text}" for label, value in (
        ("来自", notice.who), ("时间", notice.when_or_deadline),
        ("数额", notice.amount_or_metric), ("影响", notice.impact),
    ) if (text := _line(value))]


def _facts(notice: DecisionNotice) -> list[str]:
    seen = {_line(notice.title), _line(notice.summary)}
    facts = []
    for fact in notice.facts:
        text = _line(fact)
        if text and text not in seen:
            seen.add(text)
            facts.append(text)
    return facts


def render_telegram(notice: DecisionNotice, *, at=None, alert=False) -> tuple[str, str]:
    """Return (Telegram HTML, plain text) with every field kept intact."""
    title = ("⚠️ " if alert else "") + (_line(notice.title) or "系统通知")
    lines = []
    if summary := _line(notice.summary):
        lines.append(summary)
    lines.extend(f"• {text}" for text in [*_labelled(notice), *_facts(notice)])
    if action := _SUGGESTION.sub("", _line(notice.action)):
        lines.append(f"建议：{action}")
    footer = _line(notice.source) or "系统通知"
    if at is not None:
        footer += f" · {at:%m-%d %H:%M}"
    link = _line(notice.link)
    html_lines = [f"<b>{escape(title)}</b>", *(escape(line) for line in lines)]
    plain_lines = [title, *lines]
    if link:
        html_lines.append(f'<a href="{escape(link)}">查看原文</a>')
        plain_lines.append(link)
    html_lines.append(f"<i>{escape(footer)}</i>")
    plain_lines.append(footer)
    return "\n".join(html_lines), "\n".join(plain_lines)


def render_wechat(notice: DecisionNotice) -> str:
    """Plain text for the owner's chat: what happened, the key facts, then what to do."""
    title = _ALERT_MARK.sub("", _line(notice.title)).rstrip("。.!！ ")
    summary = _line(notice.summary)
    head = f"{title}：{summary}" if title and summary else title or summary
    lines = [_sentence(head)] if head else []
    details = [*_labelled(notice), *_facts(notice)]
    if details:
        lines.append("；".join(text.rstrip("。；;") for text in details) + "。")
    if action := _SUGGESTION.sub("", _line(notice.action)):
        lines.append("建议：" + _sentence(action))
    source = _line(notice.source)
    link = _line(notice.link)
    if source or link:
        lines.append(" ".join(filter(None, (f"（{source}）" if source else "", link))))
    return "\n".join(lines)


def render_voice(notice: DecisionNotice) -> str:
    """A short spoken sentence: what it is, when, and the next step. Links and markup are not spoken."""
    def spoken(value):
        return _line(_SPOKEN_STRIP.sub(" ", _URL.sub(" ", _ALERT_MARK.sub("", _line(value))))).rstrip("。.!！；; ")

    parts = [text for text in (spoken(notice.source), spoken(notice.title)) if text]
    head = "，".join(dict.fromkeys(parts))
    detail = spoken(notice.when_or_deadline) or spoken(notice.summary)
    action = spoken(_SUGGESTION.sub("", _line(notice.action)))
    return "。".join(filter(None, (head, detail, action))) + ("。" if head or detail or action else "")


_MD_LINK = re.compile(r"!?\[([^\]\n]+)\]\((?:[^()\n]|\([^)\n]*\))*\)")
_CLAUSE = re.compile(r"(?<=[。！？!?；;，,])")


def spoken_text(text) -> str:
    """Turn written notification text into one speakable line: links become their labels, markup is dropped."""
    lines = []
    for raw in str(text or "").splitlines():
        line = _MD_LINK.sub(r"\1", raw)
        line = _URL.sub(" ", line)
        line = re.sub(r"^\s*(?:#{1,6}\s+|[-*•]\s+|\d+[.)]\s+)", "", line)
        line = _line(_SPOKEN_STRIP.sub(" ", _ALERT_MARK.sub("", line.strip())))
        if line:
            lines.append(line if line.endswith(_END + ("，", ",", "：", ":")) else line + "。")
    return "".join(lines)


def fit_spoken(text: str, max_chars: int) -> str:
    """Keep whole clauses that fit the speaker's configured length; the written message carries the rest."""
    if len(text) <= max_chars:
        return text
    kept = ""
    for clause in _CLAUSE.split(text):
        room = max_chars - 1 - len(kept)
        if len(clause) > room:
            if len(kept) < max_chars // 2:
                kept += clause[:room]
            break
        kept += clause
    return kept.rstrip("，,；;：: ") + "…"


def notice_from_card(text: str, source_label: str | None = None) -> DecisionNotice:
    """Recover the facts from a rendered card (title / • bullets / 建议： / source · time)."""
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    source = ""
    if len(lines) > 1 and (_FOOTER_TIME.search(lines[-1])
                           or (source_label and lines[-1].startswith(source_label.strip()))):
        source = _FOOTER_TIME.sub("", lines.pop()).strip()
    if not lines:
        return DecisionNotice(source=source)
    title = _ALERT_MARK.sub("", lines[0]).strip()
    facts, action = [], ""
    for line in lines[1:]:
        if _SUGGESTION.match(line):
            action = _SUGGESTION.sub("", line)
        else:
            facts.append(_BULLET.sub("", line))
    return DecisionNotice(title=title, facts=facts, action=action, source=source)


def voice_brief(text: str) -> str:
    """Spoken short form of an already written notification text."""
    return render_voice(notice_from_card(text))
