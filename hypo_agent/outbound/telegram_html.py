"""Convert Markdown into Telegram Bot API safe HTML and plain-text chunks."""
from __future__ import annotations

from collections.abc import Callable
from html import escape
import re

_CODE_SPAN_RE = re.compile(r"``([^\n]+?)``|`([^`\n]+?)`")
_TRIPLE_EMPH_RE = re.compile(r"\*\*\*(?![\s*])(?P<bi_body>.+?)(?<![\s*])\*\*\*")
_BOLD_STAR_RE = re.compile(r"\*\*(?![\s*])(?P<bs_body>.+?)(?<![\s*])\*\*(?!\*)")
_BOLD_UNDER_RE = re.compile(r"(?<!\w)__(?!\s)(?![A-Za-z0-9_]+__(?!\w))(?P<bu_body>.+?)(?<!\s)__(?!\w)")
_STRIKE_RE = re.compile(r"~~(?!\s)(?P<st_body>.+?)(?<!\s)~~")
_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*(?![\s*])(?P<is_body>[^\n*]+?)(?<![\s*])\*(?!\*)")
_ITALIC_UNDER_RE = re.compile(r"(?<!\w)_(?![\s_])(?P<iu_body>[^\n_]+?)(?<![\s_])_(?!\w)")

_INLINE_RE = re.compile(
    "|".join((
        f"(?P<bi>{_TRIPLE_EMPH_RE.pattern})",
        f"(?P<bs>{_BOLD_STAR_RE.pattern})",
        f"(?P<bu>{_BOLD_UNDER_RE.pattern})",
        f"(?P<st>{_STRIKE_RE.pattern})",
        f"(?P<is>{_ITALIC_STAR_RE.pattern})",
        f"(?P<iu>{_ITALIC_UNDER_RE.pattern})",
    ))
)

_HR_RE = re.compile(r"^\s{0,3}(?:[-*_]\s*){3,}$")
_FENCE_BACKTICK_RE = re.compile(r"^\s{0,3}(`{3,})(?!.*`)\s*([A-Za-z0-9_+-]*).*$")
_FENCE_TILDE_RE = re.compile(r"^\s{0,3}(~{3,})\s*([A-Za-z0-9_+-]*).*$")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_QUOTE_RE = re.compile(r"^\s{0,3}>\s?(.*)$")
_CHECKBOX_RE = re.compile(r"^([ \t]*)[-*+•]\s+\[([ xX])\]\s+(.+?)\s*$")
_UL_RE = re.compile(r"^([ \t]*)[-*+•]\s+(.+?)\s*$")
_OL_RE = re.compile(r"^([ \t]*)(\d+)[.)]\s+(.+?)\s*$")
_TABLE_DIVIDER_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*(?::?-{2,}:?\s*)?\|?\s*$")
_TABLE_ROW_RE = re.compile(r"^\s*\|(.+)\|\s*$")
_LANG_RE = re.compile(r"^[A-Za-z0-9_+-]+$")
_BULLETS = ("•", "◦", "▪")
_STYLE_ORDER = ("b", "i", "s")


def utf16_len(text: str) -> int:
    """Return length in UTF-16 code units as counted by Telegram Bot API."""
    return len(text.encode("utf-16-le")) // 2


def split_text(text: str, limit: int = 4000) -> list[str]:
    """Preserve text while splitting to stay within Telegram's UTF-16 limit."""
    if limit < 2:
        raise ValueError("Telegram 文本分段长度至少为 2")
    parts: list[str] = []
    while utf16_len(text) > limit:
        end = min(len(text), limit)
        while utf16_len(text[:end]) > limit:
            end -= 1
        for sep in ("\n\n", "\n", " "):
            boundary = text.rfind(sep, 0, end) + len(sep)
            if boundary >= end // 2 and boundary >= len(sep):
                end = boundary
                break
        parts.append(text[:end])
        text = text[end:]
    if text:
        parts.append(text)
    return parts


def trim_text(text: str, limit: int) -> str:
    """Trim text softly near natural punctuation or spaces with an ellipsis."""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return "…"
    clipped = text[: limit - 1].rstrip()
    for sep in ("\n\n", "\n", "。", "！", "？", "；", ". ", " "):
        cut = clipped.rfind(sep)
        if cut >= int(limit * 0.65):
            end = cut + (len(sep) if sep in ("。", "！", "？", "；") else 0)
            clipped = clipped[:end].rstrip()
            break
    return clipped.rstrip("，、；：,;:") + "…"


def _sentinel_prefix(text: str) -> str:
    marker = "\ue000TG"
    while marker in text:
        marker += "X"
    return marker


def _scan_bracket_label(text: str, start: int) -> int | None:
    """Given text[start] == '[', return the matching ']' index on the same line or None."""
    depth = 0
    idx = start
    n = len(text)
    while idx < n:
        ch = text[idx]
        if ch == "\n":
            return None
        if ch == "\\" and idx + 1 < n:
            idx += 2
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return idx
        idx += 1
    return None


def _scan_paren_url(text: str, start: int) -> tuple[str, int] | None:
    """Given text[start] == '(', return (url, closing_paren_index) or None."""
    n = len(text)
    idx = start + 1
    while idx < n and text[idx] in (" ", "\t"):
        idx += 1
    if idx < n and text[idx] == "<":
        end_angle = text.find(">", idx + 1)
        if end_angle == -1 or "\n" in text[idx:end_angle]:
            return None
        url = text[idx + 1 : end_angle].strip()
        cursor = end_angle + 1
        while cursor < n and text[cursor] != ")":
            if text[cursor] == "\n":
                return None
            cursor += 1
        return (url, cursor) if cursor < n and text[cursor] == ")" else None

    depth = 1
    cursor = idx
    url_end: int | None = None
    while cursor < n:
        ch = text[cursor]
        if ch == "\n":
            return None
        if ch == "\\" and cursor + 1 < n:
            cursor += 2
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                if url_end is None:
                    url_end = cursor
                return text[idx:url_end].strip(), cursor
        elif ch in (" ", "\t") and depth == 1 and url_end is None:
            url_end = cursor
        cursor += 1
    return None


def _extract_links(
    text: str,
    prefix: str,
    links: dict[str, tuple[str, str]],
    *,
    allow_links: bool,
) -> str:
    """Replace Markdown links; external http(s) links become link tokens, others degrade to labels."""
    out: list[str] = []
    idx = 0
    n = len(text)
    while idx < n:
        is_image = text[idx] == "!" and idx + 1 < n and text[idx + 1] == "["
        b_start = idx + 1 if is_image else idx
        if text[b_start] == "[":
            b_end = _scan_bracket_label(text, b_start)
            if b_end is not None and b_end + 1 < n and text[b_end + 1] == "(":
                parsed_url = _scan_paren_url(text, b_end + 1)
                if parsed_url is not None:
                    raw_url, paren_end = parsed_url
                    raw_label = text[b_start + 1 : b_end]
                    if allow_links and raw_url.startswith(("http://", "https://")):
                        token = f"{prefix}L{len(links)}\ue001"
                        links[token] = (raw_label or raw_url, raw_url)
                        out.append(token)
                    else:
                        out.append(raw_label)
                    idx = paren_end + 1
                    continue
        out.append(text[idx])
        idx += 1
    return "".join(out)


def _parse_inline_nodes(
    text: str,
    prefix: str,
    codes: dict[str, str],
    links: dict[str, tuple[str, str]],
    *,
    allow_links: bool = True,
) -> list[tuple]:
    """Parse inline emphasis and expand sentinel tokens into AST nodes."""
    token_re = re.compile(rf"{re.escape(prefix)}([CL])(\d+)\ue001")

    def parse_atoms(chunk: str) -> list[tuple]:
        nodes: list[tuple] = []
        cursor = 0
        for tok in token_re.finditer(chunk):
            if tok.start() > cursor:
                nodes.append(("text", chunk[cursor:tok.start()]))
            key = tok.group(0)
            if tok.group(1) == "C":
                nodes.append(("code", codes[key]))
            else:
                raw_label, url = links[key]
                label_nodes = parse_chunk(raw_label) if raw_label != url else [("text", url)]
                nodes.append(("link", label_nodes, url))
            cursor = tok.end()
        if cursor < len(chunk):
            nodes.append(("text", chunk[cursor:]))
        return nodes

    def parse_chunk(chunk: str) -> list[tuple]:
        if not chunk:
            return []
        nodes: list[tuple] = []
        cursor = 0
        for match in _INLINE_RE.finditer(chunk):
            if match.start() > cursor:
                nodes.extend(parse_atoms(chunk[cursor:match.start()]))
            group = match.lastgroup
            inner = match.group(f"{group}_body")
            if group == "bi":
                tags = ("b", "i")
            elif group in ("bs", "bu"):
                tags = ("b",)
            elif group == "st":
                tags = ("s",)
            else:
                tags = ("i",)
            nodes.append(("style", tags, parse_chunk(inner)))
            cursor = match.end()
        if cursor < len(chunk):
            nodes.extend(parse_atoms(chunk[cursor:]))
        return nodes

    return parse_chunk(text)


def _canonical_styles(styles: set[str]) -> tuple[str, ...]:
    return tuple(tag for tag in _STYLE_ORDER if tag in styles)


def _serialize_nodes(
    nodes: list[tuple],
    *,
    active_styles: tuple[str, ...] = (),
    suppress_styles: set[str] | None = None,
    in_link: bool = False,
) -> tuple[str, str, bool]:
    """Serialize inline AST nodes to safe Telegram HTML + plain text without invalid tag nesting."""
    html_parts: list[str] = []
    plain_parts: list[str] = []
    open_stack: list[str] = []
    has_tags = False
    suppressed = suppress_styles or set()

    def sync_styles(target: tuple[str, ...]) -> None:
        nonlocal has_tags
        common = 0
        while common < len(open_stack) and common < len(target) and open_stack[common] == target[common]:
            common += 1
        while len(open_stack) > common:
            html_parts.append(f"</{open_stack.pop()}>")
        for tag in target[common:]:
            html_parts.append(f"<{tag}>")
            open_stack.append(tag)
            has_tags = True

    def close_all() -> None:
        while open_stack:
            html_parts.append(f"</{open_stack.pop()}>")

    def walk(subnodes: list[tuple], inherited: set[str]) -> None:
        nonlocal has_tags
        for node in subnodes:
            kind = node[0]
            if kind == "text":
                text = node[1]
                if not text:
                    continue
                sync_styles(_canonical_styles(inherited - suppressed))
                html_parts.append(escape(text, quote=False))
                plain_parts.append(text)
            elif kind == "style":
                tags, children = node[1], node[2]
                walk(children, inherited | set(tags))
            elif kind == "code":
                code_str = node[1]
                if not code_str:
                    continue
                plain_parts.append(code_str)
                if in_link:
                    sync_styles(_canonical_styles(inherited - suppressed))
                    html_parts.append(escape(code_str, quote=False))
                else:
                    # Telegram rejects <code> nested inside <b>, <i>, <s>, or <a>.
                    close_all()
                    html_parts.append(f"<code>{escape(code_str, quote=False)}</code>")
                    has_tags = True
            elif kind == "link":
                label_nodes, url = node[1], node[2]
                target = _canonical_styles(inherited - suppressed)
                sync_styles(target)
                inner_html, inner_plain, _ = _serialize_nodes(
                    label_nodes, suppress_styles=suppressed | set(target), in_link=True,
                )
                label_clean = inner_plain.strip()
                if not inner_html:
                    inner_html = escape(url, quote=False)
                html_parts.append(f'<a href="{escape(url, quote=True)}">{inner_html}</a>')
                has_tags = True
                if not label_clean or label_clean == url:
                    plain_parts.append(url)
                else:
                    plain_parts.append(f"{label_clean} ({url})")

    walk(nodes, set(active_styles))
    close_all()
    return "".join(html_parts), "".join(plain_parts), has_tags


def render_inline_telegram_html(
    text: str,
    *,
    allow_links: bool = True,
    bold_context: bool = False,
) -> tuple[str, str, bool]:
    """Render a single line of inline Markdown to (telegram_html, plain_text, has_tags)."""
    if not text:
        return "", "", False
    prefix = _sentinel_prefix(text)
    codes: dict[str, str] = {}
    links: dict[str, tuple[str, str]] = {}

    def code_repl(match: re.Match[str]) -> str:
        if match.group(1) is not None:
            raw = match.group(1)
            code = raw[1:-1] if len(raw) >= 2 and raw.startswith(" ") and raw.endswith(" ") and raw.strip() else raw
        else:
            code = match.group(2)
        token = f"{prefix}C{len(codes)}\ue001"
        codes[token] = code
        return token

    protected = _CODE_SPAN_RE.sub(code_repl, text)
    protected = _extract_links(protected, prefix, links, allow_links=allow_links)
    nodes = _parse_inline_nodes(protected, prefix, codes, links, allow_links=allow_links)
    return _serialize_nodes(nodes, active_styles=("b",) if bold_context else ())


def _indent_level(prefix: str) -> int:
    spaces = len(prefix.replace("\t", "  "))
    if spaces < 2:
        return 0
    if spaces < 4:
        return 1
    return 2


def _split_table_cells(inner: str) -> list[str]:
    cells: list[str] = []
    buf: list[str] = []
    in_code = False
    idx = 0
    n = len(inner)
    while idx < n:
        ch = inner[idx]
        if ch == "\\" and idx + 1 < n and inner[idx + 1] == "|":
            buf.append("|")
            idx += 2
            continue
        if ch == "`":
            in_code = not in_code
            buf.append(ch)
        elif ch == "|" and not in_code:
            cells.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
        idx += 1
    cells.append("".join(buf).strip())
    return cells


def parse_markdown_blocks(
    text: str,
    *,
    prose_cleaner: Callable[[str], str] | None = None,
    code_cleaner: Callable[[str], str] | None = None,
    max_code_lines: int | None = None,
    max_code_chars: int | None = None,
) -> list[tuple]:
    """Parse Markdown text into typed block tuples without stripping indentation prematurely."""
    if not text:
        return []
    blocks: list[tuple] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_lang = ""
    fence_lines: list[str] = []
    quote_lines: list[str] = []

    def push_blank() -> None:
        if blocks and blocks[-1][0] != "blank":
            blocks.append(("blank",))

    def flush_quote() -> None:
        nonlocal quote_lines
        while quote_lines and not quote_lines[0]:
            quote_lines.pop(0)
        while quote_lines and not quote_lines[-1]:
            quote_lines.pop()
        if quote_lines:
            blocks.append(("quote", list(quote_lines)))
        quote_lines = []

    def flush_fence() -> None:
        nonlocal in_fence, fence_char, fence_len, fence_lang, fence_lines
        cleaned = [code_cleaner(ln) if code_cleaner else ln.rstrip() for ln in fence_lines]
        while cleaned and not cleaned[0].strip():
            cleaned.pop(0)
        while cleaned and not cleaned[-1].strip():
            cleaned.pop()
        if cleaned:
            if max_code_lines is not None and len(cleaned) > max_code_lines:
                cleaned = cleaned[:max_code_lines]
            code = "\n".join(cleaned)
            if max_code_chars is not None and len(code) > max_code_chars:
                code = trim_text(code, max_code_chars)
            push_blank()
            blocks.append(("code", fence_lang, code))
            push_blank()
        in_fence, fence_char, fence_len, fence_lang, fence_lines = False, "", 0, "", []

    def clean_prose(raw: str) -> str:
        value = prose_cleaner(raw) if prose_cleaner else raw.strip()
        return value.strip()

    for raw_line in text.splitlines():
        if in_fence:
            close_pat = rf"^\s{{0,3}}{re.escape(fence_char)}{{{fence_len},}}\s*$"
            if re.match(close_pat, raw_line):
                flush_fence()
            else:
                fence_lines.append(raw_line)
            continue

        fence_match = _FENCE_BACKTICK_RE.match(raw_line) or _FENCE_TILDE_RE.match(raw_line)
        if fence_match:
            flush_quote()
            fence_str = fence_match.group(1)
            in_fence = True
            fence_char = fence_str[0]
            fence_len = len(fence_str)
            lang = (fence_match.group(2) or "").lower()
            fence_lang = lang if _LANG_RE.match(lang) else ""
            fence_lines = []
            continue

        quote_match = _QUOTE_RE.match(raw_line)
        if quote_match:
            cleaned = clean_prose(quote_match.group(1))
            quote_lines.append(cleaned)
            continue
        flush_quote()

        stripped = raw_line.strip()
        if not stripped or _HR_RE.match(stripped):
            push_blank()
            continue

        if "|" in stripped and _TABLE_DIVIDER_RE.match(stripped):
            if blocks and blocks[-1][0] == "table_row":
                blocks[-1] = ("table_header", blocks[-1][1])
            continue

        table_match = _TABLE_ROW_RE.match(stripped)
        if table_match:
            cells = [c for cell in _split_table_cells(table_match.group(1)) if (c := clean_prose(cell))]
            if cells:
                if blocks and blocks[-1][0] not in ("blank", "table_header", "table_row"):
                    push_blank()
                blocks.append(("table_row", cells))
            continue

        heading_match = _HEADING_RE.match(raw_line)
        if heading_match:
            clean = clean_prose(heading_match.group(1))
            if clean:
                push_blank()
                blocks.append(("heading", clean))
            continue

        cb_match = _CHECKBOX_RE.match(raw_line)
        if cb_match:
            level = _indent_level(cb_match.group(1))
            checked = cb_match.group(2).lower() == "x"
            clean = clean_prose(cb_match.group(3))
            if clean:
                blocks.append(("checkbox", level, checked, clean))
            continue

        ul_match = _UL_RE.match(raw_line)
        if ul_match:
            level = _indent_level(ul_match.group(1))
            clean = clean_prose(ul_match.group(2))
            if clean:
                blocks.append(("bullet", level, clean))
            continue

        ol_match = _OL_RE.match(raw_line)
        if ol_match:
            level = _indent_level(ol_match.group(1))
            num = ol_match.group(2)
            clean = clean_prose(ol_match.group(3))
            if clean:
                blocks.append(("ordered", level, num, clean))
            continue

        clean = clean_prose(stripped)
        if clean:
            blocks.append(("text", clean))

    flush_quote()
    if in_fence:
        flush_fence()
    while blocks and blocks[-1][0] == "blank":
        blocks.pop()
    return blocks


def _render_quote_line(line: str) -> tuple[str, str, bool]:
    if not line:
        return "", "", False
    if heading := _HEADING_RE.match(line):
        return render_inline_telegram_html(heading.group(1), bold_context=True)
    if cb := _CHECKBOX_RE.match(line):
        mark = "☑" if cb.group(2).lower() == "x" else "☐"
        pad = "  " * _indent_level(cb.group(1))
        h, p, tags = render_inline_telegram_html(cb.group(3))
        return f"{pad}{mark} {h}", f"{pad}{mark} {p}", tags
    if ul := _UL_RE.match(line):
        level = _indent_level(ul.group(1))
        pad = "  " * level
        bullet = _BULLETS[level]
        h, p, tags = render_inline_telegram_html(ul.group(2))
        return f"{pad}{bullet} {h}", f"{pad}{bullet} {p}", tags
    if ol := _OL_RE.match(line):
        pad = "  " * _indent_level(ol.group(1))
        h, p, tags = render_inline_telegram_html(ol.group(3))
        return f"{pad}{ol.group(2)}. {h}", f"{pad}{ol.group(2)}. {p}", tags
    return render_inline_telegram_html(line)


def render_block(block: tuple, *, inside_blockquote: bool = False) -> tuple[str, str, bool]:
    """Render one parsed block tuple into (html, plain, has_tags)."""
    kind = block[0]
    if kind == "blank":
        return "", "", False
    if kind == "heading":
        return render_inline_telegram_html(block[1], bold_context=True)
    if kind == "table_header":
        joined = " · ".join(c for c in block[1] if c)
        return render_inline_telegram_html(joined, bold_context=True)
    if kind == "table_row":
        joined = " · ".join(c for c in block[1] if c)
        return render_inline_telegram_html(joined)
    if kind == "checkbox":
        _, level, checked, text = block
        prefix = f"{'  ' * level}{'☑' if checked else '☐'} "
        h, p, tags = render_inline_telegram_html(text)
        return prefix + h, prefix + p, tags
    if kind == "bullet":
        _, level, text = block
        prefix = f"{'  ' * level}{_BULLETS[min(level, len(_BULLETS) - 1)]} "
        h, p, tags = render_inline_telegram_html(text)
        return prefix + h, prefix + p, tags
    if kind == "ordered":
        _, level, num, text = block
        prefix = f"{'  ' * level}{num}. "
        h, p, tags = render_inline_telegram_html(text)
        return prefix + h, prefix + p, tags
    if kind == "italic":
        text = block[1]
        return f"<i>{escape(text, quote=False)}</i>", text, True
    if kind == "code":
        _, lang, code = block
        if inside_blockquote:
            h_lines = [f"<code>{escape(ln, quote=False)}</code>" if ln else "" for ln in code.splitlines()]
            return "\n".join(h_lines), code, any(bool(ln) for ln in code.splitlines())
        cls = f' class="language-{escape(lang, quote=True)}"' if lang and _LANG_RE.match(lang) else ""
        return f"<pre><code{cls}>{escape(code, quote=False)}</code></pre>", code, True
    if kind == "quote":
        lines = block[1]
        rendered = [_render_quote_line(ln) for ln in lines]
        if inside_blockquote:
            h_lines = [f"▎ {h}" if h else "▎" for h, _, _ in rendered]
            p_lines = [f"▎ {p}" if p else "▎" for _, p, _ in rendered]
            return "\n".join(h_lines), "\n".join(p_lines), any(tags for _, _, tags in rendered)
        h_body = "\n".join(h for h, _, _ in rendered)
        p_body = "\n".join(f"▎ {p}" if p else "▎" for _, p, _ in rendered)
        return f"<blockquote>{h_body}</blockquote>", p_body, True
    return render_inline_telegram_html(block[1])


def _trimmable_block_parts(block: tuple) -> tuple[str, str] | None:
    kind = block[0]
    if kind == "text":
        return "", block[1]
    if kind == "bullet":
        _, level, text = block
        return f"{'  ' * level}{_BULLETS[min(level, len(_BULLETS) - 1)]} ", text
    if kind == "checkbox":
        _, level, checked, text = block
        return f"{'  ' * level}{'☑' if checked else '☐'} ", text
    if kind == "ordered":
        _, level, num, text = block
        return f"{'  ' * level}{num}. ", text
    if kind == "table_row":
        return "", " · ".join(c for c in block[1] if c)
    return None


def _clip_plain_for_budget(prefix: str, raw: str, remaining_utf16: int) -> str | None:
    """Clip a plain block to fit within remaining_utf16 after HTML escaping."""
    if remaining_utf16 < 20:
        return None
    full = render_inline_telegram_html(raw)[1]
    if not full:
        return None
    lo, hi = 1, len(full)
    best: str | None = None
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = prefix + trim_text(full, mid)
        if utf16_len(escape(candidate, quote=False)) <= remaining_utf16:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def render_blocks_to_telegram_html(
    blocks: list[tuple],
    *,
    max_html_utf16: int | None = None,
    inside_blockquote: bool = False,
) -> tuple[str, str, bool, bool]:
    """Render block list into (html_text, plain_text, has_tags, truncated)."""
    html_lines: list[str] = []
    plain_lines: list[str] = []
    used = 0
    has_tags = False
    truncated = False

    for block in blocks:
        kind = block[0]
        if kind == "blank":
            if html_lines and html_lines[-1] != "":
                if max_html_utf16 is not None and used + 1 > max_html_utf16:
                    truncated = True
                    break
                html_lines.append("")
                plain_lines.append("")
                used += 1
            continue

        h_line, p_line, b_tags = render_block(block, inside_blockquote=inside_blockquote)
        if not h_line and not p_line:
            continue
        sep = 1 if html_lines else 0
        cost = utf16_len(h_line) + sep

        if max_html_utf16 is not None and used + cost > max_html_utf16:
            remaining = max_html_utf16 - used - sep - 2
            clipped = None
            if (trimmable := _trimmable_block_parts(block)) is not None and remaining >= 24:
                clipped = _clip_plain_for_budget(trimmable[0], trimmable[1], remaining)
            if clipped:
                html_lines.append(escape(clipped, quote=False))
                plain_lines.append(clipped)
            elif html_lines:
                if html_lines[-1] == "":
                    html_lines.pop()
                    plain_lines.pop()
                if utf16_len("".join(html_lines)) + len(html_lines) + 2 <= max_html_utf16:
                    html_lines.append("…")
                    plain_lines.append("…")
            truncated = True
            break

        html_lines.append(h_line)
        plain_lines.append(p_line)
        used += cost
        has_tags = has_tags or b_tags

    while html_lines and html_lines[0] == "":
        html_lines.pop(0)
        plain_lines.pop(0)
    while html_lines and html_lines[-1] == "":
        html_lines.pop()
        plain_lines.pop()
    return "\n".join(html_lines), "\n".join(plain_lines), has_tags, truncated


def _split_oversized_wrapped_lines(
    lines: list[str],
    open_tag: str,
    close_tag: str,
    *,
    limit: int,
    escape_lines: bool = True,
) -> list[tuple[str, str | None]]:
    wrapper_len = utf16_len(open_tag) + utf16_len(close_tag)
    budget = max(16, limit - wrapper_len)
    chunks: list[tuple[str, str | None]] = []
    cur: list[str] = []
    cur_len = 0

    def flush() -> None:
        nonlocal cur, cur_len
        if cur:
            body = "\n".join(cur)
            if body.strip():
                chunks.append((f"{open_tag}{body}{close_tag}", "HTML"))
        cur, cur_len = [], 0

    for raw in lines:
        rendered = escape(raw, quote=False) if escape_lines else raw
        cost = utf16_len(rendered) + (1 if cur else 0)
        if cur and cur_len + cost <= budget:
            cur.append(rendered)
            cur_len += cost
            continue
        flush()
        if utf16_len(rendered) <= budget:
            cur.append(rendered)
            cur_len = utf16_len(rendered)
        else:
            # Slice ultra-long single line cleanly while ensuring escaped UTF-16 <= budget.
            rem = raw
            while rem:
                hi = len(rem)
                while hi > 1 and utf16_len(escape(rem[:hi], quote=False) if escape_lines else rem[:hi]) > budget:
                    hi = max(1, (hi * 3) // 4 if hi > 64 else hi - 1)
                part = rem[:hi]
                body = escape(part, quote=False) if escape_lines else part
                if body.strip():
                    chunks.append((f"{open_tag}{body}{close_tag}", "HTML"))
                rem = rem[hi:]
    flush()
    return chunks


def markdown_to_telegram_html_chunks(text: str, *, limit: int = 4000) -> list[tuple[str, str | None]]:
    """Convert Markdown text into Telegram send_message chunks of (text, parse_mode)."""
    if not text or not text.strip():
        return []
    blocks = parse_markdown_blocks(text)
    if not blocks:
        return [(part, None) for part in split_text(text, limit) if part.strip()]

    rendered = [(block[0], *render_block(block)) for block in blocks]
    any_tags = any(has_tags for kind, _, _, has_tags in rendered if kind != "blank")
    if not any_tags:
        plain_lines = [p for kind, _, p, _ in rendered]
        while plain_lines and plain_lines[0] == "":
            plain_lines.pop(0)
        while plain_lines and plain_lines[-1] == "":
            plain_lines.pop()
        joined_plain = "\n".join(plain_lines)
        source_for_split = text if joined_plain == text.strip() else joined_plain
        return [(part, None) for part in split_text(source_for_split, limit) if part.strip()]

    chunks: list[tuple[str, str | None]] = []
    cur_html: list[str] = []
    cur_plain: list[str] = []
    cur_html_len = 0
    cur_plain_len = 0
    cur_has_tags = False

    def flush_chunk() -> None:
        nonlocal cur_html, cur_plain, cur_html_len, cur_plain_len, cur_has_tags
        while cur_html and cur_html[0] == "":
            cur_html.pop(0)
            cur_plain.pop(0)
        while cur_html and cur_html[-1] == "":
            cur_html.pop()
            cur_plain.pop()
        if cur_html:
            if cur_has_tags:
                body = "\n".join(cur_html)
                if body.strip():
                    chunks.append((body, "HTML"))
            else:
                body = "\n".join(cur_plain)
                if body.strip():
                    chunks.append((body, None))
        cur_html, cur_plain = [], []
        cur_html_len, cur_plain_len = 0, 0
        cur_has_tags = False

    for idx, (kind, b_html, b_plain, b_tags) in enumerate(rendered):
        if kind == "blank":
            if cur_html and cur_html[-1] != "":
                cur_html.append("")
                cur_plain.append("")
                cur_html_len += 1
                cur_plain_len += 1
            continue
        if not b_html and not b_plain:
            continue

        sep = 1 if cur_html else 0
        next_has_tags = cur_has_tags or b_tags
        cand_html_len = cur_html_len + sep + utf16_len(b_html)
        cand_plain_len = cur_plain_len + sep + utf16_len(b_plain)
        cand_len = cand_html_len if next_has_tags else cand_plain_len

        if cur_html and cand_len <= limit:
            cur_html.append(b_html)
            cur_plain.append(b_plain)
            cur_html_len = cand_html_len
            cur_plain_len = cand_plain_len
            cur_has_tags = next_has_tags
            continue

        flush_chunk()

        single_len = utf16_len(b_html) if b_tags else utf16_len(b_plain)
        if single_len <= limit:
            cur_html.append(b_html)
            cur_plain.append(b_plain)
            cur_html_len = utf16_len(b_html)
            cur_plain_len = utf16_len(b_plain)
            cur_has_tags = b_tags
            continue

        # Single block exceeds Telegram's limit; split safely without breaking HTML tags.
        block = blocks[idx]
        if block[0] == "code":
            _, lang, code = block
            cls = f' class="language-{escape(lang, quote=True)}"' if lang and _LANG_RE.match(lang) else ""
            chunks.extend(
                _split_oversized_wrapped_lines(
                    code.splitlines(), f"<pre><code{cls}>", "</code></pre>", limit=limit, escape_lines=True,
                )
            )
        elif block[0] == "quote":
            line_pairs = [_render_quote_line(ln) for ln in block[1]]
            all_h = [h for h, _, _ in line_pairs]
            if any(utf16_len(h) > limit - 26 for h in all_h):
                chunks.extend((part, None) for part in split_text(b_plain, limit) if part.strip())
            else:
                chunks.extend(
                    _split_oversized_wrapped_lines(
                        all_h, "<blockquote>", "</blockquote>", limit=limit, escape_lines=False,
                    )
                )
        else:
            chunks.extend((part, None) for part in split_text(b_plain, limit) if part.strip())

    flush_chunk()
    return chunks
