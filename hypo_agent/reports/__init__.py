"""按天归档的长排查/分析报告：data_dir/reports/YYYY/MM/DD/<slug>.md。"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
import re
from hypo_agent.timezones import get_timezone
import yaml

from hypo_agent.gate.secrets import detect_secrets, redact_secrets
from hypo_agent.schema import AgentError, ReportDetail, ReportMeta

REL_PATH_RE = re.compile(r"^\d{4}/\d{2}/\d{2}/[a-zA-Z0-9][a-zA-Z0-9._-]{0,119}\.md$")
SLUG_CLEAN_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def reports_root(data_dir: str | Path) -> Path:
    return Path(data_dir) / "reports"


def _slugify(value: str, fallback: str = "report") -> str:
    ascii_part = SLUG_CLEAN_RE.sub("-", value.strip().lower()).strip("-._")
    if not ascii_part:
        ascii_part = fallback
    return ascii_part[:60]


def _resolve_safe(data_dir: str | Path, rel_path: str) -> Path:
    normalized = rel_path.strip().lstrip("/")
    if not REL_PATH_RE.fullmatch(normalized):
        raise AgentError("invalid_request", "报告路径格式无效，应为 YYYY/MM/DD/name.md")
    root = reports_root(data_dir).resolve()
    target = (root / normalized).resolve()
    if not target.is_relative_to(root):
        raise AgentError("invalid_request", "报告路径越界")
    return target


def _render_document(meta: dict, body: str) -> str:
    front = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False).strip()
    return f"---\n{front}\n---\n\n{body.lstrip()}"


def _parse_document(raw: str, rel_path: str) -> tuple[dict, str]:
    if raw.startswith("---\n"):
        end = raw.find("\n---\n", 4)
        if end != -1:
            try:
                meta = yaml.safe_load(raw[4:end]) or {}
                if isinstance(meta, dict):
                    return meta, raw[end + 5 :].lstrip("\n")
            except yaml.YAMLError:
                pass
    parts = rel_path.split("/")
    date_str = "-".join(parts[:3]) if len(parts) >= 3 else ""
    return {"title": Path(rel_path).stem, "date": date_str}, raw


def _meta_model(rel_path: str, meta: dict, body: str) -> ReportMeta:
    parts = rel_path.split("/")
    date_str = str(meta.get("date") or ("-".join(parts[:3]) if len(parts) >= 3 else ""))
    summary = str(meta.get("summary") or "").strip()
    if not summary:
        paragraph = []
        for line in body.splitlines():
            text = line.strip().strip("# >-").strip()
            if text:
                paragraph.append(text)
            elif paragraph:
                break
        summary = " ".join(paragraph)
    return ReportMeta(
        rel_path=rel_path,
        date=date_str,
        title=str(meta.get("title") or Path(rel_path).stem),
        summary=summary,
        created_at=str(meta.get("created_at") or ""),
        tsk_id=meta.get("tsk_id"),
        trace_id=meta.get("trace_id"),
        ask_id=meta.get("ask_id"),
        machine=meta.get("machine"),
        driver=meta.get("driver"),
        model=meta.get("model"),
        report_model=meta.get("report_model"),
        status=str(meta.get("status") or "done"),
        has_secrets=bool(detect_secrets(body)),
    )


def save_report(
    data_dir: str | Path,
    *,
    title: str,
    markdown: str,
    summary: str = "",
    tsk_id: str | None = None,
    trace_id: str | None = None,
    ask_id: str | None = None,
    machine: str | None = None,
    driver: str | None = None,
    model: str | None = None,
    report_model: str | None = None,
    status: str = "done",
    slug: str | None = None,
    at: datetime | None = None,
    timezone: str | None = None,
) -> ReportMeta:
    zone = get_timezone(timezone)
    stamp = (at or datetime.now(zone)).astimezone(zone)
    day_dir = reports_root(data_dir) / stamp.strftime("%Y") / stamp.strftime("%m") / stamp.strftime("%d")
    day_dir.mkdir(parents=True, exist_ok=True)
    base_slug = _slugify(slug or title, fallback=f"report-{stamp.strftime('%H%M%S')}")
    candidate = day_dir / f"{base_slug}.md"
    suffix = 2
    while candidate.exists():
        candidate = day_dir / f"{base_slug}-{suffix}.md"
        suffix += 1
    rel_path = f"{stamp.strftime('%Y/%m/%d')}/{candidate.name}"
    meta = {
        "title": title,
        "date": stamp.strftime("%Y-%m-%d"),
        "created_at": stamp.isoformat(),
        "summary": summary.strip(),
        "tsk_id": tsk_id,
        "trace_id": trace_id,
        "ask_id": ask_id,
        "machine": machine,
        "driver": driver,
        "model": model,
        "report_model": report_model,
        "status": status,
    }
    candidate.write_text(_render_document(meta, markdown), encoding="utf-8")
    return _meta_model(rel_path, meta, markdown)


def update_report_meta(data_dir: str | Path, rel_path: str, **updates) -> ReportMeta:
    path = _resolve_safe(data_dir, rel_path)
    if not path.is_file():
        raise AgentError("not_found", "没有找到这份报告")
    meta, body = _parse_document(path.read_text(encoding="utf-8"), rel_path)
    meta.update({k: v for k, v in updates.items() if v is not None})
    path.write_text(_render_document(meta, body), encoding="utf-8")
    return _meta_model(rel_path, meta, body)


def list_reports(data_dir: str | Path, *, date: str | None = None, limit: int = 100) -> list[ReportMeta]:
    root = reports_root(data_dir)
    if not root.exists():
        return []
    scan_root = root
    if date and re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        y, m, d = date.split("-")
        scan_root = root / y / m / d
        if not scan_root.is_dir():
            return []
    # 先按路径倒序剪枝，避免历史报告积累后每次全量读盘和正则扫描。
    candidates: list[tuple[str, Path]] = []
    for path in scan_root.rglob("*.md"):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if not REL_PATH_RE.fullmatch(rel):
            continue
        candidates.append((rel, path))
    candidates.sort(key=lambda item: (item[0], item[1].stat().st_mtime), reverse=True)
    items: list[ReportMeta] = []
    for rel, path in candidates[: max(limit, 1)]:
        raw = path.read_text(encoding="utf-8", errors="replace")
        meta, body = _parse_document(raw, rel)
        item = _meta_model(rel, meta, body)
        if date and item.date != date:
            continue
        items.append(item)
    items.sort(key=lambda r: (r.created_at or r.date, r.rel_path), reverse=True)
    return items[:limit]


def read_report(data_dir: str | Path, rel_path: str) -> ReportDetail:
    path = _resolve_safe(data_dir, rel_path)
    if not path.is_file():
        raise AgentError("not_found", "没有找到这份报告")
    raw = path.read_text(encoding="utf-8", errors="replace")
    meta, body = _parse_document(raw, rel_path)
    info = _meta_model(rel_path, meta, body)
    return ReportDetail(**info.model_dump(), markdown=body)


def prepare_external_copy(data_dir: str | Path, rel_path: str) -> tuple[str, list[str]]:
    """准备给外部联系人（如学弟）的 Markdown 原文副本，返回 (清理后文本, 命中的敏感类型列表)。"""
    detail = read_report(data_dir, rel_path)
    hits = detect_secrets(detail.markdown)
    safe_body = redact_secrets(detail.markdown) if hits else detail.markdown
    return safe_body, hits
