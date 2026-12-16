"""Fit text for a model by whole-item selection under one shared character budget.

Rules shared by every LLM input path:

* Spend one total budget; keep or drop whole items instead of clipping each item.
* When a single item alone exceeds what is left, cut it at paragraph/sentence boundaries,
  preferring paragraphs that carry dates, times, amounts, mentions of the owner or to-do verbs,
  and always attach an explicit ``[已截断，原文 N 字…]`` marker.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Callable, Iterable, Sequence

# Shared defaults for model-facing context; config fields default to these values.
CONTEXT_CHARS = 24_000
CONTEXT_ITEM_CHARS = 6_000
DELIVERY_FACTS_CHARS = 8_000
# Anti-abuse cap for quoted/forwarded content stored at channel ingress.
INBOUND_MAX_CHARS = 20_000

_KEY = re.compile(
    r"\d{1,4}[-/.年]\d{1,2}(?:[-/.月]\d{1,2}日?)?|\d{1,2}月\d{1,2}[日号]|\d{1,2}[:：]\d{2}|"
    r"[今明后昨]天|周[一二三四五六日天]|星期[一二三四五六日天]|上午|下午|晚上|截止|截至|deadline|due|"
    r"[¥￥$€£]\s?\d|\d+(?:\.\d+)?\s?(?:元|块|万|千|美元|USD|RMB)|"
    r"@|本人|请|需要|务必|麻烦|记得|提交|报名|缴费|付款|确认|回复|参加|安排|会议|签字|审批|填写|完成",
    re.I)
_PARAGRAPH = re.compile(r"\n\s*\n|\n")
_SENTENCE = re.compile(r"(?<=[。！？!?；;])\s*|(?<=\.)\s+")


def truncation_marker(original_chars: int, how: str = "") -> str:
    hint = f"，可用 {how} 查看全文" if how else ""
    return f"[已截断，原文 {original_chars} 字{hint}]"


def _segments(text: str) -> list[str]:
    parts = [part for part in _PARAGRAPH.split(text) if part.strip()]
    if len(parts) > 1:
        return parts
    return [part for part in _SENTENCE.split(text) if part.strip()] or [text]


def key_score(segment: str) -> int:
    return len(_KEY.findall(segment))


def fit_text(text: str, limit: int, *, how: str = "", joiner: str = "\n") -> str:
    """Return ``text`` unchanged when it fits; otherwise keep the most informative segments.

    Leading context and key-fact segments survive first, original order is preserved, and the
    result ends with a truncation marker carrying the original length.
    """
    text = text or ""
    if len(text) <= limit:
        return text
    marker = truncation_marker(len(text), how)
    room = limit - len(marker) - 1
    if room <= 0:
        return marker
    segments = _segments(text)
    if len(segments) == 1:
        return text[:room].rstrip() + "…" + marker
    ranked = sorted(range(len(segments)), key=lambda i: (i != 0, -key_score(segments[i]), i))
    chosen, used = set(), 0
    for index in ranked:
        cost = len(segments[index]) + (len(joiner) if chosen else 0)
        if used + cost <= room:
            chosen.add(index)
            used += cost
    if not chosen:
        return segments[0][:room].rstrip() + "…" + marker
    kept = joiner.join(segments[i] for i in sorted(chosen))
    return kept + "\n" + marker


@dataclass
class TextBudget:
    """A shared character budget that admits whole items until it runs out."""

    total: int
    used: int = 0
    dropped: int = 0
    _sep: int = field(default=1, repr=False)

    @property
    def remaining(self) -> int:
        return max(0, self.total - self.used)

    def take(self, text: str) -> bool:
        cost = len(text) + (self._sep if self.used else 0)
        if cost > self.remaining:
            self.dropped += 1
            return False
        self.used += cost
        return True

    def fit(self, text: str, *, how: str = "", minimum: int = 0) -> str | None:
        """Take ``text`` whole, or a marked excerpt when at least ``minimum`` chars remain."""
        if self.take(text):
            return text
        room = self.remaining - (self._sep if self.used else 0)
        if minimum and room >= minimum:
            excerpt = fit_text(text, room, how=how)
            self.used += len(excerpt) + (self._sep if self.used else 0)
            self.dropped -= 1
            return excerpt
        return None


def fit_items(items: Sequence[str], limit: int, *, newest_first: bool = True, how: str = "",
              priority: Callable[[str], float] | None = None, separator: str = "\n") -> list[str]:
    """Keep whole items within ``limit`` characters, returning them in original order.

    By default the newest (last) items win. ``priority`` overrides the order of admission.
    If even the single most important item does not fit, it is returned as a marked excerpt.
    """
    items = [item for item in items if item]
    if not items:
        return []
    order = list(range(len(items)))
    if priority is not None:
        order.sort(key=lambda i: (-priority(items[i]), -i if newest_first else i))
    elif newest_first:
        order.reverse()
    budget = TextBudget(limit, _sep=len(separator))
    kept: dict[int, str] = {}
    for index in order:
        if budget.take(items[index]):
            kept[index] = items[index]
    if not kept:
        first = order[0]
        kept[first] = fit_text(items[first], limit, how=how)
    return [kept[i] for i in sorted(kept)]


def fit_for_model(items: Iterable[str] | str, limit: int, *, how: str = "", newest_first: bool = True,
                  separator: str = "\n", priority: Callable[[str], float] | None = None) -> str:
    """Join items (or a single text) for a model prompt under one budget, with an omission note."""
    if isinstance(items, str):
        return fit_text(items, limit, how=how)
    rows = [item for item in items if item]
    note_room = 40
    kept = fit_items(rows, max(limit - note_room, 1), newest_first=newest_first, how=how,
                     priority=priority, separator=separator)
    text = separator.join(kept)
    omitted = len(rows) - len(kept)
    if omitted > 0:
        note = f"[共 {len(rows)} 条，已显示 {len(kept)} 条" + (f"，其余可用 {how} 查看]" if how else "]")
        text = (note + separator + text) if newest_first else (text + separator + note)
    return text


def listed(values: Sequence, shown: int | None = None) -> str:
    """Return a ``共 N 项，已显示 M 项`` note, or an empty string when everything is shown."""
    total = len(values)
    if shown is None or shown >= total:
        return ""
    return f"共 {total} 项，已显示 {shown} 项"
