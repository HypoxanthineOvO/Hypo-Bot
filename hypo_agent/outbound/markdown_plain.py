"""Render Markdown into clean Unicode plain text for chat channels without native Markdown rendering."""
from __future__ import annotations

import re

_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_HR_RE = re.compile(r"^\s{0,3}(?:[-*_]\s*){3,}$")
_CHECKBOX_RE = re.compile(r"^([ \t]*)[-*+]\s+\[([ xX])\]\s+(.*)$")
_UL_RE = re.compile(r"^([ \t]*)[-*+]\s+(.*)$")
_OL_RE = re.compile(r"^([ \t]*)(\d+)\.\s+(.*)$")
_QUOTE_RE = re.compile(r"^\s*>\s?(.*)$")
_STANDALONE_BOLD_RE = re.compile(r"^\s*\*\*([^*\n]+?)\*\*\s*[:：]?\s*$")
_FENCE_RE = re.compile(r"^\s*```")
_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_BOLD_RE = re.compile(r"\*\*([^*\n]+?)\*\*|__([^_\n]+?)__")
_STRIKE_RE = re.compile(r"~~([^~\n]+?)~~")
_BULLETS = ("•", "◦", "▪")


def _render_inline(text: str) -> str:
    # Preserve URLs untouched while cleaning inline Markdown syntax.
    def _link_repl(match: re.Match[str]) -> str:
        label, url = match.group(1).strip(), match.group(2).strip()
        if not label or label == url:
            return url
        return f"{label}（{url}）"

    text = _LINK_RE.sub(_link_repl, text)
    text = _INLINE_CODE_RE.sub(r"\1", text)
    text = _BOLD_RE.sub(lambda m: m.group(1) if m.group(1) is not None else m.group(2), text)
    text = _STRIKE_RE.sub(r"\1", text)
    return text


def _indent_level(prefix: str) -> int:
    spaces = len(prefix.replace("\t", "  "))
    if spaces < 2:
        return 0
    if spaces < 4:
        return 1
    return 2


def render_markdown_plain(text: str) -> str:
    """Convert common Markdown constructs into readable plain-text Unicode typography."""
    if not text:
        return text
    out: list[str] = []
    in_code_block = False
    for raw_line in text.splitlines():
        if _FENCE_RE.match(raw_line):
            in_code_block = not in_code_block
            continue
        if in_code_block:
            out.append(f"  {raw_line}" if raw_line else "")
            continue
        if _HR_RE.match(raw_line):
            out.append("————")
            continue
        heading = _HEADING_RE.match(raw_line)
        if heading:
            title = _render_inline(heading.group(2).strip())
            out.append(f"【{title}】")
            continue
        standalone_bold = _STANDALONE_BOLD_RE.match(raw_line)
        if standalone_bold:
            title = _render_inline(standalone_bold.group(1).strip())
            out.append(f"【{title}】")
            continue
        checkbox = _CHECKBOX_RE.match(raw_line)
        if checkbox:
            level = _indent_level(checkbox.group(1))
            mark = "☑" if checkbox.group(2).lower() == "x" else "☐"
            pad = "  " * level
            out.append(f"{pad}{mark} {_render_inline(checkbox.group(3))}")
            continue
        ul = _UL_RE.match(raw_line)
        if ul:
            level = _indent_level(ul.group(1))
            bullet = _BULLETS[min(level, len(_BULLETS) - 1)]
            pad = "  " * level
            out.append(f"{pad}{bullet} {_render_inline(ul.group(2))}")
            continue
        ol = _OL_RE.match(raw_line)
        if ol:
            level = _indent_level(ol.group(1))
            pad = "  " * level
            out.append(f"{pad}{ol.group(2)}. {_render_inline(ol.group(3))}")
            continue
        quote = _QUOTE_RE.match(raw_line)
        if quote:
            out.append(f"▎{_render_inline(quote.group(1))}")
            continue
        out.append(_render_inline(raw_line))
    rendered = "\n".join(out)
    rendered = re.sub(r"\n{3,}", "\n\n", rendered)
    return rendered
