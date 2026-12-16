"""Read model usage from Core, Pi sessions and proactive job state."""
from collections import defaultdict
from datetime import datetime, timedelta
import json
from math import isfinite
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from .state import core_db, table_exists

SHANGHAI = ZoneInfo("Asia/Shanghai")
TOKEN_FIELDS = {
    "input_tokens": "input",
    "output_tokens": "output",
    "cache_read_tokens": "cacheRead",
    "reasoning_tokens": "reasoning",
    "total_tokens": "totalTokens",
}


def _time(value):
    try:
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value)
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=SHANGHAI)
        if type(value) in (int, float):
            return datetime.fromtimestamp(value / 1000, SHANGHAI)
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _json_object(raw):
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _read_rows(db, table):
    if table_exists(db, table):
        for (raw,) in db.execute(f"SELECT data FROM {table}"):
            yield _json_object(raw)


def _delivery_counts():
    return dict(total=0, done=0, submitted=0, failed=0)


def _count_delivery(counts, status):
    counts["total"] += 1
    if status in ("finished", "done"):
        counts["done"] += 1
    elif status in ("submitted", "failed"):
        counts[status] += 1


def _read_core(db_path, models, in_window, stats):
    if not db_path.is_file():
        return
    with core_db(db_path) as db:
        nodes = {node["id"]: node for node in _read_rows(db, "nodes") if isinstance(node.get("id"), str)}
        for delivery in _read_rows(db, "deliveries"):
            if not any(in_window(delivery.get(field)) for field in ("submitted_at", "finished_at")):
                continue
            node_id = delivery.get("node_id")
            if not isinstance(node_id, str) or not node_id:
                continue
            node = nodes.get(node_id, {})
            keys = (node_id, node.get("kind") or delivery.get("node_kind"), node.get("key"), "default")
            model = next((models[key] for key in keys if isinstance(key, str) and models.get(key)), "unmapped")
            status = delivery.get("status")
            _count_delivery(stats["by_node"].setdefault(node_id, _delivery_counts()), status)
            _count_delivery(stats["by_model"].setdefault(model, _delivery_counts()), status)

        for task in _read_rows(db, "tasks"):
            if not in_window(task.get("updated_at")):
                continue
            executor = task.get("executor")
            if isinstance(executor, dict):
                profile = executor.get("profile") or executor.get("kind")
                if isinstance(profile, str) and profile:
                    stats["worker_tasks_by_profile"][profile] += 1


def _token_value(value):
    if type(value) is int or (type(value) is float and isfinite(value)):
        return max(value, 0)
    return 0


def _pi_file_stats(path, in_window, counts):
    has_assistant = False
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            for raw in stream:
                message = _json_object(raw).get("message")
                if not isinstance(message, dict) or message.get("role") != "assistant":
                    continue
                has_assistant = True
                if not in_window(message.get("timestamp")):
                    continue
                provider, model = message.get("provider"), message.get("model")
                if not all(isinstance(value, str) and value for value in (provider, model)):
                    continue
                total = counts.setdefault(f"{provider}/{model}", dict.fromkeys(
                    ("turns", *TOKEN_FIELDS, "cost_total"), 0))
                total["turns"] += 1
                usage = message.get("usage")
                if not isinstance(usage, dict):
                    continue
                tokens = {key: _token_value(usage.get(field, usage.get(key))) for key, field in TOKEN_FIELDS.items()}
                if tokens["reasoning_tokens"] == 0:
                    tokens["reasoning_tokens"] = _token_value(usage.get("reasoningTokens"))
                if usage.get("totalTokens", usage.get("total_tokens")) is None:
                    tokens["total_tokens"] = (tokens["input_tokens"] + tokens["output_tokens"]
                                              + tokens["cache_read_tokens"] + _token_value(usage.get("cacheWrite")))
                for key, value in tokens.items():
                    total[key] += int(value)
                cost = usage.get("cost")
                if isinstance(cost, dict):
                    total["cost_total"] += _token_value(cost.get("total"))
    except FileNotFoundError:
        pass
    return has_assistant


def _read_pi(directory, in_window, counts):
    root = directory / "nodes"
    # Older exports may have messages in the event journal. The current Pi Host
    # stores them in transcripts alongside a journal of delivery and tool events.
    message_journals = {path.parent for path in root.rglob("events.jsonl") if _pi_file_stats(path, in_window, counts)}
    for filename in ("pi.jsonl", "pi-fallback.jsonl"):
        for path in root.rglob(filename):
            if path.parent not in message_journals:
                _pi_file_stats(path, in_window, counts)


def _proactive_count(paths, table, timestamp, in_window):
    for path in dict.fromkeys(paths):
        if path.is_file():
            with core_db(path) as db:
                if table_exists(db, table):
                    return sum(in_window(at) for (at,) in db.execute(f"SELECT {timestamp} FROM {table}"))
    return 0


def collect_usage_stats(*, snapshot, data_dir: Path, hours: float = 24.0, now: datetime | None = None) -> dict:
    if not isfinite(hours) or hours <= 0:
        raise ValueError("统计时长必须为正数")
    now = now or datetime.now(SHANGHAI)
    now = now.astimezone(SHANGHAI) if now.tzinfo is not None else now.replace(tzinfo=SHANGHAI)
    cutoff = now - timedelta(hours=hours)

    def in_window(value):
        at = _time(value)
        return at is not None and cutoff <= at <= now

    data_dir = Path(data_dir).expanduser()
    env_db = os.environ.get("HYPO_AGENT_DB_PATH")
    core_path = Path(env_db).expanduser().resolve() if env_db else data_dir / "core.db"
    stats = dict(window_hours=hours, generated_at=now.isoformat(), by_model={}, by_node={},
                 pi_tokens_by_model={}, worker_tasks_by_profile=defaultdict(int), proactive_counts={})
    _read_core(core_path, snapshot.runtime.models, in_window, stats)
    _read_pi(Path(snapshot.runtime.pi_sessions_dir or data_dir / "pi-sessions").expanduser(),
             in_window, stats["pi_tokens_by_model"])
    local_state = data_dir / "proactive_state.db"
    proactive = snapshot.proactive
    for table, column, config in (
        ("idle_task_runs", "last_run_at", proactive.idle_scheduler),
        ("x_radar_seen", "first_seen_at", proactive.x_radar),
    ):
        stats["proactive_counts"][table] = _proactive_count(
            (local_state, Path(config.state_db_path).expanduser()), table, column, in_window)
    stats["worker_tasks_by_profile"] = dict(stats["worker_tasks_by_profile"])
    return stats


def _family(route):
    provider, separator, model = route.casefold().partition("/")
    if not separator:
        model = provider
    if "hydrogen" in model:
        return "Hydrogen"
    if "glm" in model:
        return "GLM"
    if "codex" in provider or model.startswith("gpt-"):
        return "Codex"
    return "其他"


def format_usage_report(stats: dict) -> str:
    models = stats["by_model"]
    tokens = stats["pi_tokens_by_model"]
    lines = [f"# 模型用量（近 {stats['window_hours']:g} 小时）", f"统计截至 {stats['generated_at']}", ""]
    for family in ("Hydrogen", "Codex", "GLM", "其他"):
        deliveries = [counts for route, counts in models.items() if _family(route) == family]
        turns = [counts for route, counts in tokens.items() if _family(route) == family]
        n = sum(counts["total"] for counts in deliveries)
        failed = sum(counts["failed"] for counts in deliveries)
        lines.append(f"- {family}：Core 派送 {n:,} 次（失败 {failed:,} 次），"
                     f"Pi 回合 {sum(counts['turns'] for counts in turns):,} 次，"
                     f"Pi token {sum(counts['total_tokens'] for counts in turns):,}")
    totals = {field: sum(item[field] for item in tokens.values()) for field in TOKEN_FIELDS}
    lines.extend(["", f"Pi token 合计 {totals['total_tokens']:,}，输入 {totals['input_tokens']:,}，"
                  f"输出 {totals['output_tokens']:,}，缓存读取 {totals['cache_read_tokens']:,}，"
                  f"推理 {totals['reasoning_tokens']:,}。",
                  f"后台执行任务 {sum(stats['worker_tasks_by_profile'].values()):,} 项，"
                  f"闲时任务记录 {stats['proactive_counts']['idle_task_runs']:,} 项，"
                  f"X 雷达新帖 {stats['proactive_counts']['x_radar_seen']:,} 条。"])
    return "\n".join(lines)
