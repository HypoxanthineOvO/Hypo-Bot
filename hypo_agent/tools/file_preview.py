"""有界地预览核心已登记的文件。"""
import asyncio
import base64
import codecs
from importlib.util import find_spec
import io
import os
from pathlib import Path
import posixpath
import re
import shutil
import stat
import sys
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile
import zlib

from hypo_agent.shared.media import (
    DEFAULT_PREVIEW_MAX_EDGE,
    DEFAULT_PREVIEW_MAX_PIXELS,
    DEFAULT_PREVIEW_MIN_SHORT_EDGE,
    compute_preview_size,
    image_mime,
    preview_size_notice,
)

try:
    from PIL import Image, ImageOps
except ImportError:
    Image = None

MAX_IMAGE_BYTES = 15 * 1024 * 1024
PREVIEW_IMAGE_BYTES = 1_200_000
PREVIEW_MAX_EDGE = DEFAULT_PREVIEW_MAX_EDGE
MAX_BYTES = 100 * 1024 * 1024
MAX_CHARS = 12_000
MAX_LIMIT = 60_000
MAX_DOCX_XML = 4 * 1024 * 1024
MAX_TEXT_COUNT_CHARS = 2 * 1024 * 1024
MAX_STREAM_COUNT_CHARS = 120_000
MAX_XLSX_COL_GAP_TABS = 64
MAX_PDF_OUTPUT_BYTES = 2 * 1024 * 1024
PDF_PAGES = 5
MAX_PDF_PAGE_SPAN = 20
WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
SHEET_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
DRAWING_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
PRESENTATION_NS = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
REL_PKG_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
REL_OFFICE_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
TEXT_EXTENSIONS = {".txt", ".md", ".markdown", ".json", ".csv", ".tsv", ".yaml", ".yml", ".toml",
                   ".xml", ".html", ".htm", ".log", ".ini", ".cfg", ".conf", ".py", ".js", ".ts",
                   ".tsx", ".jsx", ".sh", ".sql", ".tex", ".rst"}
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PPTX_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
AUDIO_VIDEO_EXTENSIONS = {".mp3", ".ogg", ".opus", ".silk", ".amr", ".aac", ".m4a", ".wav", ".flac",
                          ".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v"}


class DocumentTree(ElementTree.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ValueError("Office document XML cannot contain a DTD")


def _normalize_window(offset=None, limit=None):
    start = 0 if offset is None else max(0, int(offset))
    size = MAX_CHARS if limit is None else max(1, min(MAX_LIMIT, int(limit)))
    return start, size


class _StreamSlicer:
    """Bounded character slicer that strips trailing newlines without buffering the whole text."""

    def __init__(self, offset=None, limit=None, *, max_count_chars=MAX_STREAM_COUNT_CHARS):
        self.start, self.size = _normalize_window(offset, limit)
        self.end_target = self.start + self.size
        self.count_cap = max(self.end_target + 1, max_count_chars)
        self.chunk_parts = []
        self.pos = 0
        self.pending_newlines = 0
        self.has_more = False

    def _emit_newlines(self, count):
        if count <= 0:
            return
        piece_end = self.pos + count
        if piece_end > self.start and self.pos < self.end_target:
            overlap = min(count, self.end_target - self.pos) - max(0, self.start - self.pos)
            if overlap > 0:
                self.chunk_parts.append("\n" * overlap)
        if piece_end > self.end_target:
            self.has_more = True
        self.pos = piece_end

    def _emit_text(self, piece):
        piece_len = len(piece)
        piece_end = self.pos + piece_len
        if piece_end > self.start and self.pos < self.end_target:
            s = max(0, self.start - self.pos)
            e = min(piece_len, self.end_target - self.pos)
            self.chunk_parts.append(piece[s:e])
        if piece_end > self.end_target:
            self.has_more = True
        self.pos = piece_end

    def feed(self, part, *, is_pdf=False):
        if not part:
            return
        if is_pdf:
            segments = part.split("\f")
            for idx, seg in enumerate(segments):
                if idx > 0:
                    self.pending_newlines += 2
                if seg:
                    stripped = seg.rstrip("\n")
                    if not stripped:
                        self.pending_newlines += len(seg)
                    else:
                        if self.pending_newlines:
                            self._emit_newlines(self.pending_newlines)
                            self.pending_newlines = 0
                        self._emit_text(stripped)
                        self.pending_newlines = len(seg) - len(stripped)
            return
        stripped = part.rstrip("\n")
        if not stripped:
            self.pending_newlines += len(part)
            return
        if self.pending_newlines:
            self._emit_newlines(self.pending_newlines)
            self.pending_newlines = 0
        self._emit_text(stripped)
        self.pending_newlines = len(part) - len(stripped)

    @property
    def should_stop(self):
        return self.has_more and self.pos >= self.count_cap

    def result(self, *, eof=True):
        text = "".join(self.chunk_parts)
        meta = {
            "offset": self.start,
            "returned_chars": len(text),
        }
        if eof:
            meta["total_chars"] = self.pos
        if self.has_more:
            meta["next_offset"] = self.start + len(text)
        return text, self.has_more, meta


def _slice_stream(parts_iter, *, offset=None, limit=None, max_count_chars=MAX_STREAM_COUNT_CHARS):
    slicer = _StreamSlicer(offset, limit, max_count_chars=max_count_chars)
    eof = True
    for part in parts_iter:
        slicer.feed(part)
        if slicer.should_stop:
            eof = False
            break
    return slicer.result(eof=eof)


def _slice_text(full_text, offset=None, limit=None):
    start, size = _normalize_window(offset, limit)
    total_chars = len(full_text)
    if start >= total_chars:
        return "", False, {
            "total_chars": total_chars,
            "offset": start,
            "returned_chars": 0,
        }
    end = min(total_chars, start + size)
    chunk = full_text[start:end]
    truncated = end < total_chars
    meta = {
        "total_chars": total_chars,
        "offset": start,
        "returned_chars": len(chunk),
    }
    if truncated:
        meta["next_offset"] = end
    return chunk, truncated, meta


def _resolve_page_range(total_pages, page_start, page_end, *, default_pages, max_span):
    if total_pages is not None and total_pages <= 0:
        return 1, 0, False, None
    if page_start is None and page_end is None:
        start = 1
        end = default_pages
    else:
        start = 1 if page_start is None else int(page_start)
        end = start + default_pages - 1 if page_end is None else int(page_end)
        if end - start + 1 > max_span:
            end = start + max_span - 1
    if total_pages is not None:
        if start > total_pages:
            return start, end, False, None
        end = min(end, total_pages)
        has_more_pages = end < total_pages
        next_page = end + 1 if has_more_pages else None
    else:
        has_more_pages = False
        next_page = None
    return start, end, has_more_pages, next_page


def _build_next_action(file_id, kind, meta, limit_used):
    unit = "工作表" if kind == "xlsx" else ("幻灯片" if kind == "pptx" else "页")
    parts = []
    if "total_pages" in meta:
        page_range = meta.get("page_range")
        if page_range and len(page_range) == 2:
            parts.append(f"当前展示第 {page_range[0]}–{page_range[1]} {unit}（共 {meta['total_pages']} {unit}）")
        else:
            parts.append(f"共 {meta['total_pages']} {unit}")
    if "total_chars" in meta:
        parts.append(
            f"本段共 {meta['total_chars']} 字符，本次返回 offset={meta.get('offset', 0)} 起 {meta.get('returned_chars', 0)} 字符"
        )
    elif "returned_chars" in meta:
        parts.append(
            f"本次返回 offset={meta.get('offset', 0)} 起 {meta.get('returned_chars', 0)} 字符（后续仍有内容）"
        )

    calls = []
    if "next_offset" in meta:
        next_offset = meta["next_offset"]
        page_range = meta.get("page_range")
        if page_range and len(page_range) == 2:
            calls.append(
                f'archive.read(id="{file_id}", page_start={page_range[0]}, page_end={page_range[1]}, '
                f'offset={next_offset}, limit={limit_used})'
            )
        else:
            calls.append(f'archive.read(id="{file_id}", offset={next_offset}, limit={limit_used})')
    if "next_page" in meta:
        next_page = meta["next_page"]
        default_span = MAX_OFFICE_PARTS if kind in ("xlsx", "pptx") else PDF_PAGES
        total_pages = meta.get("total_pages")
        end_page = min(total_pages, next_page + default_span - 1) if total_pages else next_page + default_span - 1
        calls.append(f'archive.read(id="{file_id}", page_start={next_page}, page_end={end_page})')

    summary = "，".join(parts)
    if meta.get("message") and "next_offset" not in meta and meta.get("page_range") and len(meta["page_range"]) == 2:
        pr = meta["page_range"]
        if pr[0] < pr[1]:
            action = (
                f"当前页段已触及 2 MiB 预览上限，无法继续按 offset 续读；如需读完本段，"
                f'请缩小 page_start/page_end 页码范围（如逐页调用 archive.read(id="{file_id}", '
                f"page_start={pr[0]}, page_end={pr[0]})）"
            )
        else:
            action = "当前单页提取文本已超过预览上限，无法继续按 offset 续读"
        if calls:
            action += f"；若需查看后续{unit}，可调用 {calls[0]}"
    elif len(calls) == 2:
        action = f"请继续调用 {calls[0]}；若需继续后续{unit}，请调用 {calls[1]}"
    elif calls:
        action = f"请继续调用 {calls[0]}"
    else:
        action = f'请继续调用 archive.read(id="{file_id}")'

    return (
        f"当前只是首屏/分段预览（{summary}），不代表无法查看后续内容。"
        f'{action}，或在具备派工能力的节点通过 worker.spawn（填写完整任务参数并附加 inputs=["{file_id}"]）处理原件，'
        "无派工工具的对话节点可用 route.handoff 转交。"
        "不要在未读完的情况下向用户解释“只看到预览/看不到后面”。"
    )


def clip(parts):
    output, size = [], 0
    for part in parts:
        output.append(part[:MAX_CHARS - size])
        size += len(part)
        if size > MAX_CHARS:
            return "".join(output), True
    return "".join(output), False


def oversized_preview(kind, size, limit):
    message = f"{kind}超过预览大小上限（{size} 字节，上限 {limit // (1024 * 1024)} MiB）"
    return "", False, "oversized", {"message": message}


class OversizedDocument(ValueError):
    pass


def document_xml(archive, name):
    info = archive.getinfo(name)
    if info.file_size > MAX_DOCX_XML:
        raise OversizedDocument(info.file_size)
    with archive.open(info) as source:
        data = source.read(MAX_DOCX_XML + 1)
    if len(data) > MAX_DOCX_XML:
        raise OversizedDocument(len(data))
    return ElementTree.fromstring(data, parser=ElementTree.XMLParser(target=DocumentTree()))


def docx_preview(handle, *, offset=None, limit=None):
    with ZipFile(handle) as archive:
        document = document_xml(archive, "word/document.xml")
    separators = {WORD_NS + "tab": "\t", WORD_NS + "br": "\n", WORD_NS + "cr": "\n"}

    def paragraphs():
        for paragraph in document.iter(WORD_NS + "p"):
            for element in paragraph.iter():
                if element.tag == WORD_NS + "t":
                    yield element.text or ""
                elif element.tag in separators:
                    yield separators[element.tag]
            yield "\n"

    text, truncated, meta = _slice_stream(paragraphs(), offset=offset, limit=limit)
    return text, truncated, "ok", meta


def numbered_documents(archive, pattern):
    parts = []
    for name in archive.namelist():
        if match := re.fullmatch(pattern, name):
            parts.append((int(match[1]), name))
    return [(idx, name, "") for idx, (_, name) in enumerate(sorted(parts), start=1)]


def _resolve_ooxml_target(base_dir, target, names, allowed_prefix):
    raw = (target or "").strip().replace("\\", "/")
    if not raw or "\x00" in raw or ":" in raw or ".." in raw.split("/"):
        return None
    if raw.startswith("/"):
        candidate = posixpath.normpath(raw.lstrip("/"))
    else:
        candidate = posixpath.normpath(posixpath.join(base_dir, raw))
    if ".." in candidate.split("/") or candidate.startswith("/") or not candidate.lower().endswith(".xml"):
        return None
    if not candidate.startswith(allowed_prefix):
        return None
    return candidate if candidate in names else None


def _read_ooxml_rels(archive, names, rels_path, base_dir, allowed_prefix):
    if rels_path not in names:
        return {}
    rels_doc = document_xml(archive, rels_path)
    mapping = {}
    for rel in rels_doc.iter(REL_PKG_NS + "Relationship"):
        if (rel.get("TargetMode") or "").lower() == "external":
            continue
        rel_id = rel.get("Id")
        if not rel_id:
            continue
        resolved = _resolve_ooxml_target(base_dir, rel.get("Target", ""), names, allowed_prefix)
        if resolved:
            mapping[rel_id] = resolved
    return mapping


def office_ordered_parts(archive, kind):
    names = set(archive.namelist())
    if kind == "pptx":
        meta_path = "ppt/presentation.xml"
        rels_path = "ppt/_rels/presentation.xml.rels"
        if meta_path in names and rels_path in names:
            rels = _read_ooxml_rels(archive, names, rels_path, "ppt", "ppt/slides/")
            if rels:
                doc = document_xml(archive, meta_path)
                ordered = []
                for slide_list in doc.iter(PRESENTATION_NS + "sldIdLst"):
                    for slide_ref in slide_list.iterfind(PRESENTATION_NS + "sldId"):
                        rid = slide_ref.get(REL_OFFICE_NS + "id")
                        if rid and rid in rels:
                            ordered.append((len(ordered) + 1, rels[rid], ""))
                if ordered:
                    return ordered
    elif kind == "xlsx":
        meta_path = "xl/workbook.xml"
        rels_path = "xl/_rels/workbook.xml.rels"
        if meta_path in names and rels_path in names:
            rels = _read_ooxml_rels(archive, names, rels_path, "xl", "xl/worksheets/")
            if rels:
                doc = document_xml(archive, meta_path)
                ordered = []
                for sheets in doc.iter(SHEET_NS + "sheets"):
                    for sheet_ref in sheets.iterfind(SHEET_NS + "sheet"):
                        rid = sheet_ref.get(REL_OFFICE_NS + "id")
                        if rid and rid in rels:
                            label = (sheet_ref.get("name") or "").strip()
                            ordered.append((len(ordered) + 1, rels[rid], label))
                if ordered:
                    return ordered
    return numbered_documents(archive, OFFICE_PARTS[kind])


def _xlsx_col_name(position: int) -> str:
    letters = []
    n = position
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(ord("A") + rem))
    return "".join(reversed(letters))


def xlsx_rows(document, shared):
    for row in document.iter(SHEET_NS + "row"):
        column = 0
        for cell in row.iterfind(SHEET_NS + "c"):
            position = 0
            match = re.fullmatch(r"([A-Z]{1,3})[1-9][0-9]*", cell.get("r", ""))
            if match:
                for letter in match[1]:
                    position = 26 * position + ord(letter) - ord("A") + 1
            position = max(column + 1, position)
            gap = position - max(1, column)
            if gap > 0:
                if gap <= MAX_XLSX_COL_GAP_TABS:
                    yield "\t" * gap
                else:
                    col_name = _xlsx_col_name(position)
                    if column == 0:
                        yield f"[空 {position - 1} 列→{col_name}]\t"
                    else:
                        yield f"\t[空 {position - column - 1} 列→{col_name}]\t"
            column = position
            value = cell.findtext(SHEET_NS + "v") or ""
            if cell.get("t") == "s":
                index = int(value) if value.isascii() and value.isdecimal() and len(value) <= 8 else -1
                value = shared[index] if 0 <= index < len(shared) else ""
            elif cell.get("t") == "inlineStr":
                value = "".join(element.text or "" for element in cell.iter(SHEET_NS + "t"))
            yield value
        yield "\n"


def office_parts(archive, kind, parts):
    if kind == "xlsx":
        shared = []
        if "xl/sharedStrings.xml" in archive.namelist():
            strings = document_xml(archive, "xl/sharedStrings.xml")
            shared = ["".join(run.text or "" for run in item.iter(SHEET_NS + "t"))
                      for item in strings.iter(SHEET_NS + "si")]
        for number, name, label in parts:
            header = f"[工作表 {number}: {label}]\n" if label else f"[工作表 {number}]\n"
            yield header
            yield from xlsx_rows(document_xml(archive, name), shared)
            yield "\n"
    else:
        for number, name, _label in parts:
            yield f"[幻灯片 {number}]\n"
            document = document_xml(archive, name)
            has_text = False
            for element in document.iter():
                if element.tag == DRAWING_NS + "p" and has_text:
                    yield "\n"
                elif element.tag == DRAWING_NS + "t":
                    yield element.text or ""
                    has_text = True
            yield "\n\n"


OFFICE_PARTS = {"xlsx": r"xl/worksheets/sheet([0-9]{1,9})\.xml",
                "pptx": r"ppt/slides/slide([0-9]{1,9})\.xml"}
MAX_OFFICE_PARTS = 10
MAX_OFFICE_PART_SPAN = 20


def office_preview(handle, kind, *, page_start=None, page_end=None, offset=None, limit=None):
    with ZipFile(handle) as archive:
        parts = office_ordered_parts(archive, kind)
        if not parts:
            return "", False, "unreadable"
        total_pages = len(parts)
        p_start, p_end, has_more_pages, next_page = _resolve_page_range(
            total_pages, page_start, page_end,
            default_pages=MAX_OFFICE_PARTS, max_span=MAX_OFFICE_PART_SPAN,
        )
        if p_start > total_pages:
            unit = "工作表" if kind == "xlsx" else "幻灯片"
            return "", False, "ok", {
                "total_pages": total_pages,
                "page_range": [],
                "message": f"请求的起始{unit}序号 {p_start} 超过总{unit}数 {total_pages}",
            }
        selected = parts[p_start - 1:p_end]
        text, text_truncated, meta = _slice_stream(
            office_parts(archive, kind, selected), offset=offset, limit=limit
        )
    meta["total_pages"] = total_pages
    meta["page_range"] = [p_start, p_end]
    if has_more_pages:
        meta["next_page"] = next_page
    return text, text_truncated or has_more_pages, "ok", meta


def jpeg_size(data):
    # Scan marker segments until a Start of Frame, which precedes encoded pixels.
    offset = 2
    while offset + 3 < len(data) and data[offset] == 0xFF:
        marker = data[offset + 1]
        if marker == 0xFF:
            offset += 1
            continue
        offset += 2
        if marker in (0xD9, 0xDA):
            break
        if marker == 1 or 0xD0 <= marker <= 0xD7:
            continue
        size = int.from_bytes(data[offset:offset + 2], "big")
        if size < 2 or offset + size > len(data):
            break
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC) and size >= 7:
            return int.from_bytes(data[offset + 5:offset + 7], "big"), int.from_bytes(data[offset + 3:offset + 5], "big")
        offset += size
    return 0, 0


def image_size(data, mime):
    if mime == "image/png" and len(data) >= 24 and data[12:16] == b"IHDR":
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if mime == "image/gif" and len(data) >= 10:
        return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
    if mime == "image/jpeg":
        return jpeg_size(data)
    if mime == "image/webp":
        if data[12:16] == b"VP8X" and len(data) >= 30:
            return 1 + int.from_bytes(data[24:27], "little"), 1 + int.from_bytes(data[27:30], "little")
        if data[12:16] == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
            size = int.from_bytes(data[21:25], "little")
            return 1 + (size & 0x3FFF), 1 + ((size >> 14) & 0x3FFF)
        if data[12:16] == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
            return int.from_bytes(data[26:28], "little") & 0x3FFF, int.from_bytes(data[28:30], "little") & 0x3FFF
    return 0, 0


def _build_proportional_preview(data, width, height):
    """Scale down large images proportionally without cropping; keep small images untouched."""
    if Image is None:
        return data, None, width, height, False, False
    with Image.open(io.BytesIO(data)) as image:
        if image.format == "PNG" and image.info.get("default_image"):
            image.seek(1)
        image.load()
        exif_orientation = image.getexif().get(0x0112, 1)
        orig_w, orig_h = (image.height, image.width) if exif_orientation in (5, 6, 7, 8) else image.size
        target_w, target_h, aspect_protected = compute_preview_size(
            orig_w,
            orig_h,
            max_edge=PREVIEW_MAX_EDGE,
            max_pixels=DEFAULT_PREVIEW_MAX_PIXELS,
            min_short_edge=DEFAULT_PREVIEW_MIN_SHORT_EDGE,
        )
        if (
            image.format in ("JPEG", "PNG", "WEBP", "GIF")
            and exif_orientation == 1
            and (target_w, target_h) == image.size
            and len(data) <= PREVIEW_IMAGE_BYTES
        ):
            return data, None, orig_w, orig_h, False, False
        if getattr(image, "is_animated", False) and (target_w, target_h) == image.size and len(data) <= PREVIEW_IMAGE_BYTES:
            return data, None, orig_w, orig_h, False, False
        original_format = image.format
        ImageOps.exif_transpose(image, in_place=True)
        if image.size != (target_w, target_h):
            image = image.resize((target_w, target_h), Image.Resampling.LANCZOS)
        frame = image.convert("RGBA")
        if original_format == "PNG" or (len(data) <= PREVIEW_IMAGE_BYTES and original_format != "JPEG"):
            output = io.BytesIO()
            frame.save(output, "PNG")
            if output.tell() <= PREVIEW_IMAGE_BYTES:
                return (
                    output.getvalue(), "image/png", orig_w, orig_h,
                    frame.size != (orig_w, orig_h), aspect_protected,
                )
        rgb = Image.new("RGB", frame.size, "white")
        rgb.paste(frame, mask=frame.getchannel("A"))
        while True:
            for quality in (90, 80, 70, 60):
                output = io.BytesIO()
                rgb.save(output, "JPEG", quality=quality)
                if output.tell() <= PREVIEW_IMAGE_BYTES:
                    return (
                        output.getvalue(), "image/jpeg", orig_w, orig_h,
                        rgb.size != (orig_w, orig_h), aspect_protected,
                    )
            if max(rgb.size) == 1:
                raise ValueError("JPEG exceeds preview byte budget")
            new_w = max(1, rgb.width * 3 // 4)
            new_h = max(1, rgb.height * 3 // 4)
            if (new_w, new_h) == rgb.size:
                new_w, new_h = max(1, rgb.width - 1), max(1, rgb.height - 1)
            rgb = rgb.resize((new_w, new_h), Image.Resampling.LANCZOS)


def image_preview(handle, ref, mime, *, original=False, original_fetch_failed=False):
    if ref.size > MAX_IMAGE_BYTES:
        return oversized_preview("图片", ref.size, MAX_IMAGE_BYTES)
    data = handle.read(MAX_IMAGE_BYTES + 1)
    width, height = image_size(data, mime)
    if len(data) != ref.size or not width or not height:
        return "", False, "unreadable"
    out_data = data
    out_mime = mime
    preview_only = bool(getattr(ref, "preview_only", False))
    stored_ow = getattr(ref, "original_width", None)
    stored_oh = getattr(ref, "original_height", None)
    orig_w = stored_ow if (preview_only and stored_ow and stored_oh) else width
    orig_h = stored_oh if (preview_only and stored_ow and stored_oh) else height
    prev_w, prev_h = width, height
    scaled = preview_only and (orig_w, orig_h) != (prev_w, prev_h)
    aspect_protected = False
    if not original:
        try:
            preview_data, preview_mime, det_orig_w, det_orig_h, det_scaled, aspect_protected = _build_proportional_preview(
                data, width, height
            )
            if not preview_only:
                orig_w, orig_h = det_orig_w, det_orig_h
            if preview_mime is not None:
                out_data = preview_data
                out_mime = preview_mime
                prev_w, prev_h = image_size(out_data, out_mime)
                if not prev_w or not prev_h:
                    prev_w, prev_h = det_orig_w, det_orig_h
            scaled = (orig_w, orig_h) != (prev_w, prev_h) or det_scaled
        except Exception:
            # Keep original image if Pillow cannot decode a valid headered image (e.g. uncommon variant).
            out_data, out_mime = data, mime
            prev_w, prev_h = width, height
            if not preview_only:
                orig_w, orig_h, scaled, aspect_protected = width, height, False, False
    fetch_failed = bool(original_fetch_failed or (original and preview_only))
    notice = preview_size_notice(
        orig_w, orig_h, prev_w, prev_h,
        aspect_protected=aspect_protected,
        file_id=ref.id,
        original_fetch_failed=fetch_failed,
    )
    text = f"[图片附件：{ref.name}，{out_mime}，{notice}，原文件 {ref.size} 字节]"
    meta = {
        "mime": out_mime,
        "media_kind": "image",
        "width": prev_w,
        "height": prev_h,
        "original_width": orig_w,
        "original_height": orig_h,
        "preview_width": prev_w,
        "preview_height": prev_h,
        "scaled": scaled,
        "aspect_protected": aspect_protected,
        "original_available": (not preview_only) or bool(getattr(ref, "asset_id", None)),
        "preview_only": preview_only,
        "image": {"data": base64.b64encode(out_data).decode("ascii"), "mime_type": out_mime},
    }
    if fetch_failed:
        meta["original_fetch_failed"] = True
    return text, False, "ok", meta


def pdf_library_page_count():
    """Fallback executed in a subprocess, printing total PDF page count."""
    if find_spec("pypdf"):
        from pypdf import PdfReader
        print(len(PdfReader(sys.stdin.buffer).pages), flush=True)
    else:
        import fitz
        with fitz.open(stream=sys.stdin.buffer.read(MAX_BYTES + 1), filetype="pdf") as document:
            print(document.page_count, flush=True)


def pdf_library_preview(page_start=1, page_end=PDF_PAGES):
    """Fallback executed in a subprocess, with the PDF on stdin and text on stdout."""
    start = max(1, int(page_start))
    end = max(start, int(page_end))
    if find_spec("pypdf"):
        from pypdf import PdfReader
        reader = PdfReader(sys.stdin.buffer)
        total = len(reader.pages)
        for index in range(start - 1, min(end, total)):
            print(reader.pages[index].extract_text() or "", end="\f", flush=True)
    else:
        import fitz
        with fitz.open(stream=sys.stdin.buffer.read(MAX_BYTES + 1), filetype="pdf") as document:
            for index in range(start - 1, min(end, document.page_count)):
                print(document[index].get_text(), end="\f", flush=True)


async def _probe_pdf_pages(handle, *, pdfinfo, has_library):
    candidates = []
    if pdfinfo:
        candidates.append((
            [pdfinfo, "-"],
            lambda text: int(match[1]) if (match := re.search(r"^Pages:\s*(\d+)\s*$", text, re.MULTILINE)) else None,
        ))
    if has_library:
        candidates.append((
            [sys.executable, "-X", "utf8", "-c",
             "from hypo_agent.tools.file_preview import pdf_library_page_count; pdf_library_page_count()"],
            lambda text: int(text.strip()) if text.strip().isascii() and text.strip().isdecimal() else None,
        ))
    for command, parser in candidates:
        handle.seek(0)
        process = await asyncio.create_subprocess_exec(
            *command, stdin=handle, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        try:
            async with asyncio.timeout(4):
                output, _ = await process.communicate()
            if process.returncode == 0:
                count = parser(output.decode("utf-8", errors="replace"))
                if count is not None:
                    return count
        except (TimeoutError, OSError, ValueError):
            pass
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.communicate()
            handle.seek(0)
    return None


async def pdf_preview(handle, *, page_start=None, page_end=None, offset=None, limit=None):
    pdfinfo = shutil.which("pdfinfo")
    pdftotext = shutil.which("pdftotext")
    has_library = bool(find_spec("pypdf") or find_spec("fitz"))
    if not pdftotext and not has_library:
        return "", False, "extractor_unavailable"

    total_pages = await _probe_pdf_pages(handle, pdfinfo=pdfinfo, has_library=has_library)
    p_start, p_end, has_more_pages, next_page = _resolve_page_range(
        total_pages, page_start, page_end,
        default_pages=PDF_PAGES, max_span=MAX_PDF_PAGE_SPAN,
    )
    if total_pages is not None and p_start > total_pages:
        return "", False, "ok", {
            "total_pages": total_pages,
            "page_range": [],
            "message": f"请求的起始页码 {p_start} 超过总页数 {total_pages}",
        }

    sentinel_needed = total_pages is None
    expected_pages = p_end - p_start + 1
    request_end = p_end + 1 if sentinel_needed else p_end

    if pdftotext:
        command = [pdftotext, "-f", str(p_start), "-l", str(request_end), "-enc", "UTF-8", "-", "-"]
    else:
        command = [sys.executable, "-X", "utf8", "-c",
                   f"from hypo_agent.tools.file_preview import pdf_library_preview; pdf_library_preview({p_start}, {request_end})"]

    handle.seek(0)
    process = await asyncio.create_subprocess_exec(*command, stdin=handle, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.DEVNULL)
    output_truncated = False
    saw_sentinel_page = False
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    slicer = _StreamSlicer(offset, limit, max_count_chars=0)
    bytes_read = 0
    ff_count = 0

    def _consume_text(piece):
        nonlocal ff_count, saw_sentinel_page
        if not piece:
            return
        if not sentinel_needed:
            slicer.feed(piece, is_pdf=True)
            return
        if ff_count >= expected_pages:
            saw_sentinel_page = True
            return
        remaining_ff = expected_pages - ff_count
        parts = piece.split("\f")
        if len(parts) - 1 < remaining_ff:
            ff_count += len(parts) - 1
            slicer.feed(piece, is_pdf=True)
            return
        prefix = "\f".join(parts[:remaining_ff]) + "\f"
        tail = "\f".join(parts[remaining_ff:])
        ff_count = expected_pages
        if prefix:
            slicer.feed(prefix, is_pdf=True)
        if tail:
            saw_sentinel_page = True

    try:
        async with asyncio.timeout(10):
            while bytes_read < MAX_PDF_OUTPUT_BYTES:
                chunk = await process.stdout.read(min(65536, MAX_PDF_OUTPUT_BYTES - bytes_read))
                if not chunk:
                    _consume_text(decoder.decode(b"", final=True))
                    break
                bytes_read += len(chunk)
                _consume_text(decoder.decode(chunk, final=False))
                if saw_sentinel_page:
                    break
            else:
                extra = await process.stdout.read(1)
                if extra:
                    if sentinel_needed and ff_count >= expected_pages:
                        saw_sentinel_page = True
                    else:
                        output_truncated = True
                else:
                    _consume_text(decoder.decode(b"", final=True))
            if not output_truncated and not saw_sentinel_page:
                if await process.wait():
                    return "", False, "unreadable"

        if saw_sentinel_page:
            has_more_pages = True
            next_page = p_end + 1

        text, text_truncated, meta = slicer.result(eof=not output_truncated)
        if output_truncated:
            text_truncated = True
            meta.pop("total_chars", None)
            next_pos = meta["offset"] + meta["returned_chars"]
            if meta["returned_chars"] > 0 and next_pos < slicer.pos:
                meta["next_offset"] = next_pos
            else:
                meta.pop("next_offset", None)
                meta["message"] = (
                    "当前页段提取文本超过 2 MiB 预览上限，无法继续按 offset 续读，"
                    "请缩小 page_start/page_end 页码范围（如逐页读取）或处理原件"
                )
        if total_pages is not None:
            meta["total_pages"] = total_pages
        meta["page_range"] = [p_start, p_end]
        if has_more_pages:
            meta["next_page"] = next_page
        return text, text_truncated or has_more_pages, "ok", meta
    except TimeoutError:
        return "", False, "timeout"
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.communicate()


def preview_kind(ref):
    suffix = Path(ref.name).suffix.lower()
    mime = ref.mime.partition(";")[0].strip().lower()
    if suffix == ".docx" or mime == DOCX_MIME:
        return "docx"
    if suffix == ".xlsx" or mime == XLSX_MIME:
        return "xlsx"
    if suffix == ".pptx" or mime == PPTX_MIME:
        return "pptx"
    if suffix == ".pdf" or mime == "application/pdf":
        return "pdf"
    if suffix in AUDIO_VIDEO_EXTENSIONS or mime.startswith(("audio/", "video/")):
        return "media"
    if suffix in TEXT_EXTENSIONS or mime.startswith("text/") or mime == "application/json":
        return "text"
    return None


def read_text(handle, *, offset=None, limit=None):
    start, size = _normalize_window(offset, limit)
    end_target = start + size
    chunk_parts = []
    pos = 0
    has_more = False
    eof = False
    count_cap = max(end_target + 1, MAX_TEXT_COUNT_CHARS)
    with io.TextIOWrapper(handle, encoding="utf-8-sig") as source:
        while pos < count_cap:
            piece = source.read(min(65536, count_cap - pos))
            if not piece:
                eof = True
                break
            piece_len = len(piece)
            piece_end = pos + piece_len
            if piece_end > start and pos < end_target:
                slice_start = max(0, start - pos)
                slice_end = min(piece_len, end_target - pos)
                chunk_parts.append(piece[slice_start:slice_end])
            if piece_end > end_target:
                has_more = True
            pos = piece_end
            if has_more and pos >= count_cap:
                break
    text = "".join(chunk_parts)
    meta = {
        "offset": start,
        "returned_chars": len(text),
    }
    if eof:
        meta["total_chars"] = pos
    if has_more:
        meta["next_offset"] = start + len(text)
    return text, has_more, "ok", meta


async def extract(root, ref, *, original=False, original_fetch_failed=False,
                  page_start=None, page_end=None, offset=None, limit=None):
    if ref.size > MAX_BYTES:
        return oversized_preview("文件", ref.size, MAX_BYTES)
    try:
        path = (root / ref.path).resolve()
        if not path.is_relative_to(root) or Path(ref.path).is_absolute():
            return "", False, "unreadable"
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != ref.size:
                return "", False, "unreadable"
            mime = image_mime(os.pread(handle.fileno(), 16, 0))
            if mime:
                return await asyncio.to_thread(
                    image_preview, handle, ref, mime,
                    original=original, original_fetch_failed=original_fetch_failed,
                )
            kind = preview_kind(ref)
            if kind == "pdf":
                return await pdf_preview(
                    handle, page_start=page_start, page_end=page_end, offset=offset, limit=limit
                )
            if kind == "docx":
                return await asyncio.to_thread(docx_preview, handle, offset=offset, limit=limit)
            if kind in ("xlsx", "pptx"):
                return await asyncio.to_thread(
                    office_preview, handle, kind,
                    page_start=page_start, page_end=page_end, offset=offset, limit=limit,
                )
            if kind == "text":
                return await asyncio.to_thread(read_text, handle, offset=offset, limit=limit)
            if kind == "media":
                return "", False, "metadata_only"
            return "", False, "unsupported"
    except OversizedDocument as exc:
        return oversized_preview("Office 单个 XML", exc.args[0], MAX_DOCX_XML)
    except FileNotFoundError:
        return "", False, "missing"
    except (OSError, ValueError, RuntimeError, KeyError, EOFError, BadZipFile, ElementTree.ParseError, zlib.error):
        return "", False, "unreadable"


async def preview(root, ref, *, original=False, original_fetch_failed=False,
                  page_start=None, page_end=None, offset=None, limit=None):
    text, truncated, status, *extra = await extract(
        root.resolve(), ref, original=original, original_fetch_failed=original_fetch_failed,
        page_start=page_start, page_end=page_end, offset=offset, limit=limit,
    )
    meta = dict(extra[0]) if extra else {}
    if truncated and status == "ok":
        _, limit_used = _normalize_window(offset, limit)
        meta["next_action"] = _build_next_action(ref.id, preview_kind(ref), meta, limit_used)
    return {"name": ref.name, "mime": ref.mime, "size": ref.size, "file_id": ref.id,
            "preview_status": "no_text" if status == "ok" and not text.strip() else status,
            "text": text, "truncated": truncated, **meta}
