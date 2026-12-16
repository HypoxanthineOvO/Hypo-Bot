"""有界地预览核心已登记的文件。"""
import asyncio
import base64
from importlib.util import find_spec
import io
import os
from pathlib import Path
import re
import shutil
import stat
import sys
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile
import zlib

from hypo_agent.inbox.media import image_mime

MAX_IMAGE_BYTES = 15 * 1024 * 1024
MAX_BYTES = 100 * 1024 * 1024
MAX_CHARS = 12_000
MAX_DOCX_XML = 4 * 1024 * 1024
PDF_PAGES = 5
WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
SHEET_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
DRAWING_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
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


def docx_preview(handle):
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

    text, truncated = clip(paragraphs())
    return text.rstrip("\n"), truncated, "ok"


def numbered_documents(archive, pattern):
    parts = []
    for name in archive.namelist():
        if match := re.fullmatch(pattern, name):
            parts.append((int(match[1]), name))
    return sorted(parts)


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
            yield "\t" * (position - max(1, column))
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
        for number, name in parts:
            yield f"[工作表 {number}]\n"
            yield from xlsx_rows(document_xml(archive, name), shared)
            yield "\n"
    else:
        for number, name in parts:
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


def office_preview(handle, kind):
    with ZipFile(handle) as archive:
        parts = numbered_documents(archive, OFFICE_PARTS[kind])
        if not parts:
            return "", False, "unreadable"
        text, truncated = clip(office_parts(archive, kind, parts[:MAX_OFFICE_PARTS]))
    return text.rstrip("\n"), truncated or len(parts) > MAX_OFFICE_PARTS, "ok"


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


def image_preview(handle, ref, mime):
    if ref.size > MAX_IMAGE_BYTES:
        return oversized_preview("图片", ref.size, MAX_IMAGE_BYTES)
    data = handle.read(MAX_IMAGE_BYTES + 1)
    width, height = image_size(data, mime)
    if len(data) != ref.size or not width or not height:
        return "", False, "unreadable"
    text = f"[图片附件：{ref.name}，{mime}，{width}x{height}，{ref.size} 字节]"
    return text, False, "ok", {"mime": mime, "media_kind": "image", "width": width, "height": height,
                               "image": {"data": base64.b64encode(data).decode("ascii"), "mime_type": mime}}


def pdf_library_preview():
    """Fallback executed in a subprocess, with the PDF on stdin and text on stdout."""
    if find_spec("pypdf"):
        from pypdf import PdfReader
        pages = iter(PdfReader(sys.stdin.buffer).pages)
        for _ in range(PDF_PAGES):
            page = next(pages, None)
            if page is None:
                break
            print(page.extract_text() or "", end="\f", flush=True)
    else:
        import fitz
        with fitz.open(stream=sys.stdin.buffer.read(MAX_BYTES + 1), filetype="pdf") as document:
            for index in range(min(PDF_PAGES, document.page_count)):
                print(document[index].get_text(), end="\f", flush=True)


async def pdf_preview(handle):
    if extractor := shutil.which("pdftotext"):
        command = [extractor, "-f", "1", "-l", str(PDF_PAGES), "-enc", "UTF-8", "-", "-"]
    elif find_spec("pypdf") or find_spec("fitz"):
        command = [sys.executable, "-X", "utf8", "-c",
                   "from hypo_agent.tools.file_preview import pdf_library_preview; pdf_library_preview()"]
    else:
        return "", False, "extractor_unavailable"

    process = await asyncio.create_subprocess_exec(*command, stdin=handle, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.DEVNULL)
    try:
        async with asyncio.timeout(6):
            try:
                output = await process.stdout.readexactly(MAX_CHARS * 4 + 1)
            except asyncio.IncompleteReadError as exc:
                if await process.wait():
                    return "", False, "unreadable"
                output = exc.partial
        decoded = output.decode("utf-8", errors="replace")
        text, truncated = clip([decoded.rstrip("\f\n").replace("\f", "\n\n")])
        return text, truncated or decoded.count("\f") >= PDF_PAGES, "ok"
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


def read_text(handle):
    with io.TextIOWrapper(handle, encoding="utf-8-sig") as source:
        text = source.read(MAX_CHARS + 1)
    return text[:MAX_CHARS], len(text) > MAX_CHARS, "ok"


async def extract(root, ref):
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
                return await asyncio.to_thread(image_preview, handle, ref, mime)
            kind = preview_kind(ref)
            if kind == "pdf":
                return await pdf_preview(handle)
            if kind == "docx":
                return await asyncio.to_thread(docx_preview, handle)
            if kind in ("xlsx", "pptx"):
                return await asyncio.to_thread(office_preview, handle, kind)
            if kind == "text":
                return await asyncio.to_thread(read_text, handle)
            if kind == "media":
                return "", False, "metadata_only"
            return "", False, "unsupported"
    except OversizedDocument as exc:
        return oversized_preview("Office 单个 XML", exc.args[0], MAX_DOCX_XML)
    except FileNotFoundError:
        return "", False, "missing"
    except (OSError, ValueError, RuntimeError, KeyError, EOFError, BadZipFile, ElementTree.ParseError, zlib.error):
        return "", False, "unreadable"


async def preview(root, ref):
    text, truncated, status, *extra = await extract(root.resolve(), ref)
    return {"name": ref.name, "mime": ref.mime, "size": ref.size, "file_id": ref.id,
            "preview_status": "no_text" if status == "ok" and not text.strip() else status,
            "text": text, "truncated": truncated, **(extra[0] if extra else {})}
