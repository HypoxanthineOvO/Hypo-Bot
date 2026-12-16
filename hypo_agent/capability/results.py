"""日志保留完整结构化返回；附件仅留登记元数据，超限保留结构化前缀。"""
import json

RESULT_LIMIT_BYTES = 8 * 1024


def json_size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def file_metadata(value):
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key == "files" and isinstance(item, list):
                result[key] = [{k: f[k] for k in ("name", "size", "mime") if k in f}
                               for f in item if isinstance(f, dict)]
            else:
                result[key] = file_metadata(item)
        return result
    if isinstance(value, list):
        return [file_metadata(item) for item in value]
    return value


def fit_result(value, budget):
    if json_size(value) <= budget:
        return value
    if isinstance(value, str):
        low, high = 0, min(len(value), budget)
        while low < high:
            middle = (low + high + 1) // 2
            if json_size(value[:middle] + "…") <= budget:
                low = middle
            else:
                high = middle - 1
        return value[:low] + "…" if json_size("…") <= budget else ""
    if isinstance(value, dict):
        kept = {}
        for key, item in value.items():
            remaining = budget - (json_size({**kept, key: None}) - 4)
            if remaining < 4:
                break
            kept[key] = fit_result(item, remaining)
        return kept
    if isinstance(value, list):
        kept = []
        for item in value:
            remaining = budget - (json_size([*kept, None]) - 4)
            if remaining < 4:
                break
            kept.append(fit_result(item, remaining))
        return kept
    return None


def detail_result(value):
    safe = file_metadata(value)
    if json_size(safe) <= RESULT_LIMIT_BYTES:
        return safe, False
    overhead = json_size({"truncated": True, "data": None}) - 4
    result = {"truncated": True, "data": fit_result(safe, RESULT_LIMIT_BYTES - overhead)}
    return result, True
