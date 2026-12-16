"""Publish and update project cards from Hermes coding sessions."""

import argparse
from collections import defaultdict
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
import re

from . import OpsNotifier, cards
from ._runner import (
    DATA_DIR, TZ, deliver_message, hermes_home, load_fleet, locked_state, notification, read_legacy, save_state, version_key,
)

log = logging.getLogger(__name__)
STATE_PATH = DATA_DIR / "coding_watch_state.json"
# Reserved extension point: set to a positive value when delayed completion
# reminders are implemented.  Zero deliberately disables that follow-up.
REMIND_AFTER_S: int = 0
PENDING_TELEGRAM_MAX_AGE_S = 6 * 3600
PROVIDER_LABELS = {
    "codex": "Codex", "vsp-codex": "VSP Codex", "claude": "Claude Code", "dsh": "DSH",
    "opencode": "OpenCode", "devin": "Devin", "vspi": "VSPi", "vspi-alpha": "VSPi Alpha",
    "kimi": "Kimi Code", "antigravity": "Antigravity",
}
LEGACY_SOURCE_REVISION = "fleet-primary-v4-vspi-alpha-completions-coalesced"
CONTROL_TEXT = re.compile(r"<!--.*?(?:-->|\Z)|<pre\b[^>]*>.*?(?:</pre\s*>|\Z)", re.I | re.S)
PROMPT_BLOCK = re.compile(
    r"<(?:ADDITIONAL_METADATA|CONTEXT_SUMMARY|SYSTEM_MESSAGE|USER_SETTINGS_CHANGE)>.*?</(?:ADDITIONAL_METADATA|CONTEXT_SUMMARY|SYSTEM_MESSAGE|USER_SETTINGS_CHANGE)>",
    re.I | re.S,
)
PROMPT_PREFIX = re.compile(r"^(?:〔[^〕]{1,32}〕\s*)+")
CLAUSE_SPLIT = re.compile(r"[。？！?!；;\n]")
AUTOMATED_REVIEW = re.compile(
    r"you are performing a strict\b|\bverdict\s*:\s*(?:request changes|approve(?:d)?|reject(?:ed)?)\b", re.I)
REVIEW_TITLE = re.compile(
    r"(?:(?:automated|strict|code|codex|agent|final)\s+)*review(?:er|\s+re-?check)?|自动评审|代码审查|评审|复核", re.I)
SHORT_WAIT = re.compile(
    r"(?:still\s+)?waiting (?:on|for)\b[^.!?。！？\n]*[.!?。！？]?|"
    r"(?:继续|仍在)?等待[^。！？\n]*[。！？]?|(?:再等等|还在等)[。！？]?", re.I)
IN_PROGRESS = re.compile(
    r"已(?:经)?(?:交给?后台|放到后台|转入后台|让\s*Manager\s*停下)|"
    r"(?:还没|尚未|暂未)(?:出|有|拿到|返回)(?:最终)?结果|"
    r"正在后台|仍在(?:进行|运行|执行)|已经开始执行|"
    r"(?:handed off|running|continues?)\b[^.\n]{0,60}\bin the background\b", re.I)
COMPLETED = re.compile(r"最终(?:结果|状态)[：:]|(?:全部|均已|测试已|任务已)完成|\ball tests passed\b", re.I)
DELEGATED_PREFIX = re.compile(r"^\s*〔上级[｜|]")
WORKER_PROMPT_PREFIX = re.compile(
    r"^\s*(?:你是\s*Hypo-Agent\s*委派的后台只读排查员工|"
    r"你是受父协调\s*Agent（AGY\s*主线）委派的外置单跳子代理|"
    r"你是负责把技术排障证据整理成清晰人话报告的助理|"
    r"主人已明确批准下方这项具体操作，请严格按已批准范围执行)"
)
DELEGATED_CONTRACT = re.compile(
    r"^\s*(?:你是[^\n]{0,80}严格\*{0,2}只读\*{0,2}架构与安全(?:边界)?(?:审计|审查)员|"
    r"You\s+are\s+the\s+independent\s+\*{0,2}strict\s+read-only\s+architecture\s+and\s+security\s+auditor\*{0,2})",
    re.I,
)
PIPELINE_PROMPT = re.compile(
    r"^\s*(?:#\s*)?(?:\d{4}-\d{2}-\d{2}\s*(?:IC\s*|机器人\s*)?午报[：:]|"
    r"独立审稿意见[：:]\s*请修改一次\b|"
    r"本期配图\b(?=[\s\S]{0,240}news-pipeline)|"
    r"每日一期[：:]\s*吃瓜视频|"
    r"图片视觉审核任务)",
    re.I,
)
SMOKE_PROBE_PROMPT = re.compile(
    r"^\s*(?:Reply\s+with\s+(?:exact(?:ly)?\s+(?:the\s+single\s+word|string)\s+)?(?:OK|['\"]?[A-Z0-9_]{2,40}['\"]?)(?:\s+only|\s+and\s+nothing\s+else)?[.。!]?|"
    r"This\s+is\s+a\s+latency\s+check\.\s*Reply\s+with\s+exactly\b|"
    r"(?:只|仅)回复[：:\s]*(?:OK|[A-Z0-9_]{3,40}|两个字[：:]\s*\S+)(?:[，,。\s]*(?:不要(?:改任何文件|调用任何工具)|不调用工具|两个字母)[。.]*)?|"
    r"这是(?:一次模型连通性测试|升级后的连通性检查)[。.]?)\s*$",
    re.I,
)
NON_INTERACTIVE_SOURCES = {"exec", "review", "mcp", "subagent", "cortex_trajectory_source_cli"}
NON_INTERACTIVE_CODEX_ORIGINATORS = {
    "codex_exec", "codex-exec", "codex_review", "codex-review", "codex_mcp", "codex-mcp",
}
NON_INTERACTIVE_ORIGINS = {"subagent", "exec", "cli-noninteractive", "pipeline", "cron", "schedule"}
NON_INTERACTIVE_ENTRYPOINTS = {"exec", "print", "headless", "acp", "non-interactive", "subagent"}


def event_key(host, record):
    return ":".join((host, record["provider"], str(record["session_id"]), str(record["completion_id"])))


def event_version(host, record):
    return version_key(event_key(host, record), {field: record.get(field) for field in (
        "completed_at", "event_type", "cwd", "title", "session_title", "question", "final_text", "continuation",
    )})


def strip_prompt_noise(text):
    value = PROMPT_BLOCK.sub(" ", str(text or ""))
    value = re.sub(r"</?USER_REQUEST>", " ", value, flags=re.I)
    value = CONTROL_TEXT.sub("\n", value).strip()
    return PROMPT_PREFIX.sub("", value).strip()


def clean_lines(text):
    text = strip_prompt_noise(text)
    for line in text.splitlines():
        line = re.sub(r"^\s*(?:#{1,6}\s+|[-*•]\s+|\d+[.)]\s+)", "", line)
        if line := " ".join(line.split()):
            yield line


def _first_clause(text):
    """The first complete clause of a message; the whole message when it has no clause break."""
    compact = " ".join(strip_prompt_noise(text).split())
    if not compact:
        return ""
    first = CLAUSE_SPLIT.split(compact, 1)[0].strip(" ，,：:")
    return first if len(first) >= 4 else compact


def resolve_title_and_question(record, project):
    session_title = " ".join(strip_prompt_noise(record.get("session_title")).split())
    question = " ".join(strip_prompt_noise(record.get("question")).split())
    raw_title = " ".join(strip_prompt_noise(record.get("title")).split())
    if not question and raw_title and raw_title != session_title:
        question = raw_title
    if session_title:
        return session_title, question
    if raw_title and not CLAUSE_SPLIT.search(raw_title) and not raw_title.startswith(("请先", "Hey", "嗯", "就是")):
        return raw_title, "" if raw_title == question else question
    clause = _first_clause(raw_title or question)
    if project and clause:
        return f"{project} · {clause}", question or raw_title
    if project:
        return f"{project} · 会话更新", question or raw_title
    return clause or "编程会话更新", question or raw_title


def sources_with_records(snapshot):
    records = defaultdict(list)
    for record in snapshot.get("completions", []):
        if isinstance(record, dict) and all(record.get(key) for key in ("provider", "session_id", "completion_id")):
            records[record.get("source_id", ""), record["provider"]].append(record)
    for source in snapshot.get("sources", []):
        if not isinstance(source, dict):
            continue
        providers = source.get("providers") or [source.get("provider")]
        for provider in filter(None, providers):
            source_id = source.get("source_id", "")
            yield source_id, provider, records.get((source_id, provider), [])


def _is_automated_cwd(cwd):
    text = str(cwd or "").strip()
    if not text:
        return False
    if "/.vspi/agent-sessions/" in text:
        return True
    parts = Path(text).parts
    if any(part.lower() == "agy-subagents" for part in parts):
        return True
    for index in range(len(parts) - 1):
        if parts[index] == ".pipeline" and parts[index + 1] == "tmp":
            return True
    return False


def is_subagent_record(record):
    thread_source = str(record.get("thread_source") or "").strip().lower()
    if thread_source:
        return thread_source != "user"
    if any(record.get(field) for field in ("is_subagent", "subagent", "parent_thread_id", "parent_session_id", "agent_path")):
        return True
    if _is_automated_cwd(record.get("cwd")):
        return True
    delegation_depth = record.get("delegation_depth")
    if isinstance(delegation_depth, (int, float)) and not isinstance(delegation_depth, bool) and delegation_depth > 0:
        return True
    source = record.get("source")
    if isinstance(source, dict) or str(source or "").strip().lower() in NON_INTERACTIVE_SOURCES:
        return True
    originator = str(record.get("originator") or "").strip().lower()
    if originator in NON_INTERACTIVE_CODEX_ORIGINATORS or originator.startswith(("codex_exec", "codex-exec")):
        return True
    if str(record.get("origin") or "").strip().lower() in NON_INTERACTIVE_ORIGINS:
        return True
    entrypoint = str(record.get("entrypoint") or "").strip().lower()
    if entrypoint.startswith("sdk") or entrypoint in NON_INTERACTIVE_ENTRYPOINTS:
        return True
    provider = str(record.get("provider") or "").strip().lower()
    profile_name = str(record.get("profile_name") or "").strip().lower()
    if provider in {"vspi", "vspi-alpha"} and profile_name and profile_name != "agent":
        return True
    for field in ("first_prompt", "question", "title", "session_title"):
        raw = str(record.get(field) or "")
        if not raw:
            continue
        if (
            DELEGATED_PREFIX.search(raw)
            or WORKER_PROMPT_PREFIX.search(raw)
            or DELEGATED_CONTRACT.search(raw)
            or PIPELINE_PROMPT.search(raw)
        ):
            return True
    # Smoke probes only mute the current turn; never mute a session permanently
    # because of an initial connectivity check in first_prompt.
    turn_prompt = str(record.get("question") or record.get("title") or "")
    if turn_prompt and SMOKE_PROBE_PROMPT.search(turn_prompt):
        return True
    return False


def is_noise(record):
    if is_subagent_record(record):
        return True
    body = strip_prompt_noise(record.get("final_text"))
    if record.get("event_type") != "question" and len(body) <= 100 and SHORT_WAIT.fullmatch(body):
        return True
    if record["provider"].lower() != "codex":
        return False
    titles = [strip_prompt_noise(record.get(field)) for field in ("session_title", "title")]
    prompt = strip_prompt_noise(record.get("question"))
    if not any(AUTOMATED_REVIEW.search(text) for text in [*titles, prompt, body]):
        return False
    return not any(title and not AUTOMATED_REVIEW.search(title) and not REVIEW_TITLE.fullmatch(title)
                   for title in titles)


def session_key(host, record):
    return json.dumps([host, record["provider"], str(record["session_id"])], ensure_ascii=False)


def task_question(record):
    for name in ("question", "title", "session_title"):
        if text := " ".join(strip_prompt_noise(record.get(name)).split()):
            return text
    return str(record["completion_id"])


def task_groups(ordered):
    group = []
    session = question = None
    for host, record in ordered:
        key, prompt = session_key(host, record), task_question(record)
        if group and (session != key or (question != prompt and record.get("continuation") is not True)):
            yield session, group_host, group
            group = []
        if not group:
            session, question, group_host = key, prompt, host
        group.append(record)
    if group:
        yield session, group_host, group


def queue_card(state, key, host, ordered, timestamp, *, remind_after_s: int = REMIND_AFTER_S):
    latest = ordered[-1]
    for candidate in reversed(ordered):
        if candidate.get("event_type") == "question" and candidate["completed_at"] >= latest["completed_at"] - 5:
            latest = candidate
            break
    at = datetime.fromtimestamp(latest["completed_at"], TZ)
    project = Path(latest["cwd"]).name if latest.get("cwd") else ""
    title, user_message = resolve_title_and_question(latest, project)
    question = task_question(latest)
    body = strip_prompt_noise(latest.get("final_text"))
    active = state["active_cards"].get(key, {})
    continuation = latest.get("continuation") is True
    same_task = active and (active["question"] == task_question(ordered[0]) or ordered[0].get("continuation") is True)
    if continuation:
        question = active["question"] if same_task else task_question(ordered[0])
        user_message = question
    notes = list(active["stage_notes"]) if same_task else []
    notes.extend(_first_clause(next(clean_lines(item.get("final_text")), ""))
                 for item in ordered if item is not latest and item["completed_at"] <= latest["completed_at"])
    notes = list(dict.fromkeys(filter(None, notes)))
    count = (active.get("rounds", 1) if same_task else 0) + len(ordered)
    provider = latest["provider"]
    label = PROVIDER_LABELS.get(provider, provider.title())
    needs_input = latest.get("event_type") == "question"
    in_progress = latest.get("event_type") == "goal_started" or (
        latest.get("event_type") != "goal_terminal" and bool(IN_PROGRESS.search(body) and not COMPLETED.search(body)))
    status = "waiting" if needs_input else "running" if in_progress else "completed"
    card = cards.render_coding_session(
        label, title, body, project=project, host=host, user_message=user_message,
        needs_input=needs_input, in_progress=in_progress, merged_count=count, prior_notes=notes, at=at,
    )
    keys = [event_version(host, item) for item in ordered]
    version = version_key(f"coding:{event_key(host, latest)}", keys)
    message = notification(card, "coding-watch", "notice", "projects", version,
                           source_label=f"编程会话 · {label}")
    message["occurred_at"] = at.isoformat()
    message["notice"] = cards.coding_notice(provider=provider, session_id=latest["session_id"], project=project,
                                            title=title, status=status, host=host)
    if same_task and (message_id := active.get("message_id")):
        if message_id == state.get("last_topic_message_id"):
            message["edit_message_id"] = message_id
        else:
            message["replace_message_id"] = message_id
    latest_note = _first_clause(next(clean_lines(body), ""))
    stages = [note for note in notes if note != latest_note] + ([latest_note] if latest_note else [])
    return {
        "message": message, "session": key, "event_keys": keys,
        "card": {"question": question, "title": title, "stage_notes": stages,
                 "rounds": count, "updated_at": timestamp,
                 "remind_after_s": max(0, int(remind_after_s))},
    }


def deliver_pending(state, path, pending, notifier, timestamp, dry_run):
    message = pending["message"]
    key = message["dedup_key"]
    expired = timestamp - pending["card"]["updated_at"] >= PENDING_TELEGRAM_MAX_AGE_S
    if not dry_run:
        save_state(path, state)
    result = deliver_message(notifier, message, dry_run=dry_run, archive_only=expired)
    active = state["active_cards"].get(pending["session"], {})
    first_delivery = result.tg_ok and not all(event in state["notified"] for event in pending["event_keys"])
    if first_delivery:
        state["notified"].update(dict.fromkeys(pending["event_keys"], timestamp))
    if first_delivery and active.get("updated_at", 0) <= pending["card"]["updated_at"]:
        card = dict(pending["card"], message_id=result.tg_message_id)
        state["active_cards"][pending["session"]] = card
        previous_id = state.get("last_topic_message_id")
        message_id = result.tg_message_id
        if message_id != pending["message"].get("edit_message_id"):
            # A receipt recovered after another card was posted can have an older Telegram ID.
            newer = (not all(value and value.isascii() and value.isdecimal() for value in (previous_id, message_id))
                     or int(message_id) > int(previous_id))
            if newer:
                state["last_topic_message_id"] = message_id
    telegram_done = expired or result.telegram_done
    if telegram_done and result.core_ok:
        if not result.tg_ok:
            if expired:
                log.warning("编程通知 %s 超过 6 小时未收到 Telegram 回执，停止重试", key)
            state["expired"].update(dict.fromkeys(pending["event_keys"], timestamp))
        del state["pending"][key]
    if not dry_run:
        save_state(path, state)
    return telegram_done


def run_tick(*, state_path=STATE_PATH, legacy_path=None, fleet=None, notifier=None,
             now=None, dry_run=False, seed_only=False, remind_after_s: int = REMIND_AFTER_S):
    now = now or datetime.now(TZ)
    timestamp = now.timestamp()
    cutoff = (now - timedelta(days=14)).timestamp()
    notifier = notifier or OpsNotifier()
    with locked_state(state_path, dry_run=dry_run) as (path, state, first):
        if first:
            legacy = read_legacy(legacy_path or hermes_home() / "state/fleet-session-watch/state.json")
            state.update({key: legacy[key] for key in ("initialized_sources", "notified")
                          if isinstance(legacy.get(key), dict)})
        initialized = state.setdefault("initialized_sources", {})
        notified = state.setdefault("notified", {})
        for key, stamp in list(notified.items()):
            if isinstance(stamp, dict):
                stamp = stamp.get("ts")
            if not isinstance(stamp, (int, float)) or stamp < cutoff:
                del notified[key]
        expired = state.setdefault("expired", {})
        for key, stamp in list(expired.items()):
            if stamp < cutoff:
                del expired[key]
        active = state.setdefault("active_cards", {})
        for key, card in list(active.items()):
            if card.get("updated_at", 0) < cutoff:
                del active[key]
        pending = state.setdefault("pending", {})
        blocked_sessions = set()
        if not seed_only:
            for update in list(pending.values()):
                if not deliver_pending(state, path, update, notifier, timestamp, dry_run):
                    blocked_sessions.add(update["session"])
        queued = {key for update in pending.values() for key in update["event_keys"]}
        fleet = fleet if fleet is not None else load_fleet()
        if fleet is None:
            log.error("编程会话探测模块未加载，本轮巡检失败")
            return False
        try:
            snapshots = fleet.collect_all("completions")
        except Exception:
            log.warning("无法读取编程会话，稍后重试")
            return False
        records_to_send = {}
        for host, result in snapshots.items():
            if not result.ok or not result.snapshot:
                continue
            host = host.title()
            for source_id, provider, records in sources_with_records(result.snapshot):
                skey = ":".join((host, provider, source_id))
                legacy_key = f"{skey}:{LEGACY_SOURCE_REVISION}"
                if skey not in initialized and legacy_key in initialized:
                    initialized[skey] = initialized[legacy_key]
                if seed_only or skey not in initialized:
                    initialized[skey] = timestamp
                    continue
                for record in records:
                    key = event_version(host, record)
                    completed = record.get("completed_at")
                    if (not isinstance(completed, (int, float)) or not completed >= cutoff
                            or completed <= initialized[skey] or key in notified or key in queued or key in expired
                            or event_key(host, record) in notified):
                        continue
                    if not is_noise(record):
                        records_to_send[key] = (host, record)
        ordered = sorted(records_to_send.values(), key=lambda row: row[1]["completed_at"])
        for key, host, group in task_groups(ordered):
            if key in blocked_sessions:
                continue
            try:
                update = queue_card(state, key, host, group, timestamp, remind_after_s=remind_after_s)
            except (ValueError, OverflowError, OSError):
                log.warning("编程会话的完成时间无效")
                continue
            pending[update["message"]["dedup_key"]] = update
            if not deliver_pending(state, path, update, notifier, timestamp, dry_run):
                blocked_sessions.add(key)
        return not pending or seed_only


def main():
    parser = argparse.ArgumentParser(description="巡检编程会话")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--seed-only", action="store_true")
    args = parser.parse_args()
    return int(not run_tick(dry_run=args.dry_run, seed_only=args.seed_only))


if __name__ == "__main__":
    raise SystemExit(main())
