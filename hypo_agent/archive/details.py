"""档案写入的稳定明细，不需要从一行标题反推实际改动。"""


def write_detail(kind, obj, source_refs, *, before_version=0, status="applied"):
    text = obj.text if kind == "quote" else obj.body
    return {"kind": "archive_write", "record_type": kind, "id": obj.id,
        "title": getattr(obj, "title", "") or ("原话" if kind == "quote" else "判断方式"),
        "text_summary": text[:240] + ("…" if len(text) > 240 else ""),
        "attached_to": obj.attached_to if kind == "quote" else [],
        "applies_to": getattr(obj, "applies_to", None), "source_refs": source_refs,
        "before_version": before_version, "version": getattr(obj, "version", 1), "status": status}
