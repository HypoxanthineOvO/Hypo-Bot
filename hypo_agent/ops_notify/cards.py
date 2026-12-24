"""Render operations cards in Telegram HTML and plain text from structured decision facts."""
from collections import Counter
from collections.abc import Mapping
from datetime import date as Date
from html import escape
import json
import os
import re

from hypo_agent.outbound.telegram_html import (
    parse_markdown_blocks, render_block, render_blocks_to_telegram_html, render_inline_telegram_html, trim_text,
    utf16_len,
)
from hypo_agent.schema import DecisionNotice, now
from hypo_agent.shared.notices import render_telegram
from .users import UserDirectory

_CODE = re.compile(r"```[^\n]*\n.*?(?:```|\Z)|```[^\n]*?```|<pre\b[^>]*>.*?(?:</pre\s*>|\Z)", re.I | re.S)
_INTERNAL = re.compile(
    r"(?<![a-z0-9_])(?:evt|bat|snd|nd|dlv|tsk|ask|cap|jr|fil|qt|ps|obj)_[a-z0-9_-]+|"
    r"(?:[a-z0-9_./-]*/)?user\.slice(?:/[^\s，。；、<>]*)?|\buser-[0-9]+\.slice\b|"
    r"\bavg(?:10|60|300)(?:=[^\s,;，；]+)?(?:/avg(?:10|60|300)(?:=[^\s,;，；]+)?)*|"
    r"\bcross-state=[\w-]+|累计整理\s*0\s*块", re.I)
_FORMAT = re.compile(r"</?(?:b|strong|i|em|code|p|li|ul|br)(?:\s[^<>]*)?/?>", re.I)
_JSON_START = re.compile(r"[{\[]")
_DECODER = json.JSONDecoder()


def _without_json(text):
    parts, cursor = [], 0
    while match := _JSON_START.search(text, cursor):
        start = match.start()
        parts.append(text[cursor:start])
        try:
            value, end = _DECODER.raw_decode(text, start)
        except ValueError:
            parts.append(text[start])
            cursor = start + 1
            continue
        if isinstance(value, list) and (len(value) < 3
                and not any(isinstance(item, (dict, list)) for item in value)):
            parts.append(text[start:end])
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def _clean(value):
    if value is None or isinstance(value, (Mapping, list, tuple, set)):
        return ""
    text = _CODE.sub(" ", str(value))
    text = _without_json(text)
    text = _INTERNAL.sub(" ", text)
    text = _FORMAT.sub(" ", text)
    text = re.sub(r"!?\[([^\]\n]+)\]\([^)\n]+\)", r"\1", text)
    text = re.sub(r"(?m)^\s*(?:#{1,6}\s+|[-*•]\s+|[0-9]+[.)]\s+)", "", text)
    text = re.sub(r"\*\*|__|`|⚠\ufe0f?", "", text)
    return " ".join(text.split()).strip(" ·，,；;、/")


def card_notice(title, bullets=(), *, suggestion="", source="系统通知", summary="", **facts) -> DecisionNotice:
    """Collect a card's facts into a DecisionNotice; only cleaning, never clipping."""
    if isinstance(bullets, str):
        bullets = (bullets,)
    return DecisionNotice(
        title=_clean(title) or "系统通知", summary=_clean(summary),
        facts=list(dict.fromkeys(text for value in bullets if (text := _clean(value)))),
        action=re.sub(r"^建议\s*[:：]\s*", "", _clean(suggestion)), source=_clean(source) or "系统通知",
        **{key: _clean(value) for key, value in facts.items()})


def render_notice(notice: DecisionNotice, *, at=None, alert=False, show_time=True) -> tuple[str, str]:
    return render_telegram(notice, at=(at or now()) if show_time else None, alert=alert)


def render_card(title, bullets=(), *, suggestion="", source="系统通知", at=None, alert=False,
                show_time=True, max_bullets: int | None = None) -> tuple[str, str]:
    """Lay out and escape a card. Every bullet is kept; Telegram chunking owns the length limit.

    ``max_bullets`` is accepted for older JSON callers and ignored.
    """
    return render_notice(card_notice(title, bullets, suggestion=suggestion, source=source),
                         at=at, alert=alert, show_time=show_time)


def _rows(value):
    if isinstance(value, Mapping):
        return [value]
    if isinstance(value, str):
        return [value]
    return value or ()


def _pick(row, *keys):
    return next((row[key] for key in keys if row.get(key) not in (None, "")), "")


_GENERIC_PRESSURE_CGROUPS = frozenset({
    "/sys/fs/cgroup",
    "/sys/fs/cgroup/user.slice",
    "/sys/fs/cgroup/system.slice",
    "user.slice",
    "system.slice",
})
_CGROUP_USER_MARKER = re.compile(r"(?:^|/)(?:user-\d+(?:\.slice)?|user@\d+\.service|u\d+)(?:/|$)")


def _fmt_gb(value: float) -> str:
    return f"{value:.1f} GB" if value < 10 else f"{value:.0f} GB"


def _is_system_cgroup(cgroup: str) -> bool:
    if not cgroup or _CGROUP_USER_MARKER.search(cgroup):
        return False
    return cgroup.startswith("/sys/fs/cgroup/") or any(
        cgroup.endswith(suffix) or f"{suffix}/" in cgroup for suffix in (".slice", ".service", ".scope")
    )


def _resolve_rescue_owner(users: UserDirectory, user, cgroup: str) -> str:
    name = _clean(users.resolve_user(user))
    if (not name or name == "未知用户") and cgroup and cgroup != user:
        name = _clean(users.resolve_user(cgroup))
    if (not name or name == "未知用户") and _is_system_cgroup(cgroup):
        return "系统服务"
    return name or "未知用户"


def _parse_psi_score(raw) -> float:
    if isinstance(raw, (int, float)):
        return float(raw)
    if not isinstance(raw, str):
        return 0.0
    head = raw.split("/", 1)[0].strip()
    try:
        return float(head)
    except ValueError:
        return 0.0


def _format_pressure_sources(rows, users: UserDirectory) -> str:
    pool = os.environ.get("HYPO_OPS_TASK_POOL_UNIT", "").removesuffix(".service")
    by_owner = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        for source in row.get("pressure_sources") or ():
            if isinstance(source, Mapping):
                cgroup = str(source.get("cgroup") or "").strip().rstrip("/")
                mem_gb = source.get("memory_gb")
                psi = _parse_psi_score(source.get("psi"))
            else:
                cgroup = str(source or "").strip().rstrip("/")
                mem_gb = None
                psi = 0.0
            if not cgroup or cgroup in _GENERIC_PRESSURE_CGROUPS or (
                    pool and cgroup == f"/sys/fs/cgroup/user.slice/{pool}.service"):
                continue
            owner = _resolve_rescue_owner(users, cgroup, cgroup)
            unit = _clean(users.unit_hint(cgroup))
            detail = "任务池" if pool and unit == pool else unit
            valid_mem = float(mem_gb) if type(mem_gb) in (int, float) and 0 < mem_gb < float("inf") else 0.0
            cand = (psi, 1 if detail else 0, valid_mem, detail)
            prev = by_owner.get(owner)
            if prev is None:
                by_owner[owner] = cand
            else:
                best_psi = max(prev[0], psi)
                best_mem = max(prev[2], valid_mem)
                best_detail = prev[3] if (prev[1], prev[0], prev[2]) >= (cand[1], psi, valid_mem) else detail
                by_owner[owner] = (best_psi, 1 if best_detail else 0, best_mem, best_detail)
    if not by_owner:
        return ""
    ranked = sorted(by_owner.items(), key=lambda kv: (kv[1][0], kv[1][2]), reverse=True)
    labels = []
    for owner, (_, _, mem_gb, detail) in ranked:
        parts = []
        if detail:
            parts.append(detail)
        if mem_gb >= 1.0:
            parts.append(_fmt_gb(mem_gb))
        labels.append(f"{owner}（{' '.join(parts)}）" if parts else owner)
    return "施压：" + "、".join(labels)


def render_rescue_kills(events, *, users=None, at=None, show_time=True) -> tuple[str, str]:
    if users is None:
        users = UserDirectory.load()
    elif isinstance(users, Mapping):
        users = UserDirectory(users.get("by_uid"), users.get("by_username"))
    rows = list(_rows(events))
    grouped = Counter()
    memory_peaks = {}
    reasons = Counter()
    min_avail_gb = None
    for row in rows:
        if isinstance(row, Mapping):
            cgroup = str(_pick(row, "cgroup", "cgroup_path", "slice") or "")
            user = _pick(row, "user", "username", "uid", "account", "owner") or cgroup
            comm = _pick(row, "comm", "process", "app", "unit", "service")
            unit = comm or cgroup
            memory = row.get("memory_gb")
            if reason := _clean(row.get("reason")):
                reasons[reason] += 1
            avail = row.get("mem_available_gb")
            if type(avail) in (int, float) and 0 <= avail < float("inf"):
                min_avail_gb = avail if min_avail_gb is None else min(min_avail_gb, avail)
        else:
            cgroup = str(row)
            user = unit = row
            memory = None
        name = _resolve_rescue_owner(users, user, cgroup)
        app = _clean(users.unit_hint(unit) or (unit if unit != user and "/" not in str(unit) else ""))
        if not app and cgroup:
            app = _clean(users.unit_hint(cgroup))
        group = (name, app)
        grouped[group] += 1
        if type(memory) in (int, float) and 0 < memory < float("inf"):
            memory_peaks[group] = max(memory, memory_peaks.get(group, 0))
    if not grouped:
        return render_card("内存保护状态", ("没有任务被终止。",), source="内存保护", at=at, show_time=show_time)
    total = sum(grouped.values())
    bullets = []
    top_reason = reasons.most_common(1)[0][0] if reasons else ""
    if top_reason and min_avail_gb is not None:
        bullets.append(f"原因：{top_reason}（可用 {_fmt_gb(min_avail_gb)}）")
    elif top_reason:
        bullets.append(f"原因：{top_reason}")
    elif min_avail_gb is not None:
        bullets.append(f"现场：可用内存 {_fmt_gb(min_avail_gb)}")

    ordered = sorted(grouped.items(), key=lambda kv: (memory_peaks.get(kv[0], 0), kv[1]), reverse=True)
    for (name, app), count in ordered:
        target = f"{name} {app or '任务'}"
        peak = memory_peaks.get((name, app))
        if count > 1 and peak is not None:
            bullets.append(f"被杀：{target} ×{count}（峰值 {peak:.1f} GB）")
        elif count > 1:
            bullets.append(f"被杀：{target} ×{count}")
        elif peak is not None:
            bullets.append(f"被杀：{target}（约 {peak:.1f} GB）")
        else:
            bullets.append(f"被杀：{target}")
    if pressure := _format_pressure_sources(rows, users):
        bullets.append(pressure)

    heaviest = next(((name, app) for (name, app), _ in ordered if memory_peaks.get((name, app))), None)
    if heaviest:
        name, app = heaviest
        suggestion = (f"先确认 {name} 的 {app or '任务'} 是否需要重跑；如需重跑，请降低并发或给它单独设内存上限"
                      f"（峰值约 {memory_peaks[heaviest]:.1f} GB）。")
    else:
        name, app = ordered[0][0]
        suggestion = f"先确认 {name} 的 {app or '任务'} 是否需要重跑，并检查同时运行的大内存任务。"
    return render_card(f"内存保护终止 {total} 个进程", bullets, suggestion=suggestion,
                       source="内存保护", alert=True, at=at, show_time=show_time)


def _btrfs_issue(value):
    issue = _clean(value)
    if threshold := re.search(r"(?:file )?workspace below\s+([\d.]+)\s*(?:gib|gb)", issue, re.I):
        return f"文件整理空间低于 {threshold[1]} GiB"
    for pattern, label in (
        (r"enospc|no space left", "文件系统空间不足"),
        (r"read[ -]?only|\berofs\b", "文件系统已变为只读"),
        (r"device errors?|\bi/o errors?\b", "存储设备出现读写错误"),
    ):
        if re.search(pattern, issue, re.I):
            return label
    return issue


def _btrfs_suggestion(issues, available_gb, unallocated_gb, *, alert) -> str:
    if "文件系统已变为只读" in issues:
        return "文件系统已只读，写入会失败：先查看 dmesg 中的 Btrfs 报错，再决定是否需要重新挂载或检修。"
    if "存储设备出现读写错误" in issues:
        return "运行 btrfs device stats 确认出错的设备，并尽快备份该设备上的重要数据。"
    if not (issues or alert):
        return ""
    parts = [f"{label} {value:g} GiB" for label, value in (("可用", available_gb), ("未分配", unallocated_gb))
             if value is not None]
    space = f"（当前{'，'.join(parts)}）" if parts else ""
    return f"先清理大文件或旧快照释放空间{space}，再执行 btrfs balance 回收数据块。"


def render_btrfs_status(kind, *, unallocated_gb=None, available_gb=None, headroom_gb=None,
                         issues=(), chunks=0, active_minutes=0.0, status="not-needed", at=None,
                         show_time=True, extra_bullets=(), suggestion="") -> tuple[str, str]:
    issues = list(dict.fromkeys(name for issue in _rows(issues) if (name := _btrfs_issue(issue))))
    state = str(status).lower().replace("_", "-")
    kind = str(kind).lower().replace("_", "-")
    alert = bool(issues) or state in {"alert", "failed", "error", "critical"} or kind in {"alert", "failed", "error"}
    if alert:
        title = "Btrfs 存储需要检查"
    elif state in {"completed", "done", "success", "ok"} and chunks:
        title = "Btrfs 空间整理完成"
    elif state in {"running", "active", "in-progress"}:
        title = "Btrfs 正在整理空间"
    elif state == "not-needed":
        title = "Btrfs 空间充足"
    else:
        title = "Btrfs 存储状态"
    space = [f"{label} {value:g} GiB" for label, value in (
        ("可用", available_gb), ("未分配", unallocated_gb), ("整理余量", headroom_gb)) if value is not None]
    bullets = ["、".join(issues)] if issues else []
    if space:
        bullets.append("，".join(space))
    if chunks > 0:
        bullets.append(f"已整理 {chunks} 个数据块" + (f"，用时约 {active_minutes:g} 分钟" if active_minutes > 0 else ""))
    if not bullets:
        bullets.append("当前无需整理空间。" if state == "not-needed" and not alert else "请查看存储检查结果。")
    extra_bullets = _rows(extra_bullets)
    bullets.extend(extra_bullets)
    return render_card(title, bullets, suggestion=suggestion or _btrfs_suggestion(
                           issues, available_gb, unallocated_gb, alert=alert),
                       source="存储巡检", alert=alert, at=at, show_time=show_time)


def render_heartbeat(host, state, *, detail="", duration_min=None, at=None) -> tuple[str, str]:
    state = str(state).strip().lower().replace("_", "-")
    alert = state in {"down", "offline", "missing", "failed", "unreachable", "lost", "timeout", "alert", "stale"}
    name = _clean(host)
    if alert:
        title = f"{name} 连不上了" if name else "主机心跳中断"
        lost = f"已失联约 {duration_min:g} 分钟" if duration_min is not None else ""
        return render_card(title, (detail or "连续几次探测都没有回应，上面跑的服务可能停了。",
                                   lost, name and f"主机 {name}"),
                           suggestion=(f"确认 {name} 是否在维护或重启；若不是，检查它的电源、网络和远程管理口。"
                                       if name else "确认这台主机是否在维护；若不是，检查电源、网络和远程管理口。"),
                           source="主机监控", alert=True, at=at)
    elif state in {"recovered", "restored", "back", "back-online"}:
        title = "主机心跳已恢复"
    elif state in {"up", "online", "ok", "healthy", "alive"}:
        title = "主机运行正常"
    else:
        title = "主机心跳状态"
    duration = f"持续约 {duration_min:g} 分钟" if duration_min is not None else ""
    return render_card(title, (" · ".join(filter(None, (name, duration))), detail),
                       source="主机监控", alert=alert, at=at)


_PROVIDER = {value.lower(): value for value in (
    "Codex", "Claude Code", "DSH", "OpenCode", "Devin", "VSPi", "VSPi Alpha", "VSP Codex", "Kimi Code", "Antigravity")}
_PROVIDER.update({"claude": "Claude Code", "kimi": "Kimi Code", "vsp-codex": "VSP Codex", "vspi-alpha": "VSPi Alpha"})
_WRAPPER_TAG = re.compile(
    r"<(?:ADDITIONAL_METADATA|CONTEXT_SUMMARY|SYSTEM_MESSAGE|USER_SETTINGS_CHANGE)>.*?</(?:ADDITIONAL_METADATA|CONTEXT_SUMMARY|SYSTEM_MESSAGE|USER_SETTINGS_CHANGE)>",
    re.I | re.S,
)
_USER_WRAPPER = re.compile(r"</?USER_REQUEST>|<!--.*?(?:-->|\Z)", re.I | re.S)
_RAW_PRE = re.compile(r"<pre\b[^>]*>.*?(?:</pre\s*>|\Z)", re.I | re.S)
_DSH_PREFIX = re.compile(r"^(?:〔[^〕]{1,32}〕\s*)+")
_SPEAKER_PREFIX = re.compile(r"(?m)^([ \t]*(?:#{1,6}[ \t]+|[-*•][ \t]+|\d+[.)][ \t]+)?)[ \t]*[你我][：:][ \t]*")

# Telegram caps one message at 4096 UTF-16 units; the quoted prompt may use at most half of the body budget.
CODING_QUESTION_MAX_CHARS = 1800
CODING_QUESTION_EXPANDABLE_CHARS = 90
CODING_BODY_VISIBLE_CHARS = 1200
CODING_BODY_VISIBLE_LINES = 22
CODING_BODY_MIN_FOLD_CHARS = 180


_OPTION_LINE = re.compile(r"^\s*(?:[-*•]|\d+[.)、]|[A-Ha-h][.)、]|[（(]?[0-9A-Ha-h一二三四五六七八][)）])\s*(.+)$")
_QUESTION_END = re.compile(r"[^。！？!?\n]*[？?]")


def coding_blocker(summary) -> str:
    """Pull the assistant's actual question and listed options out of its final message."""
    if summary is None or isinstance(summary, (Mapping, list, tuple, set)):
        return ""
    text = _RAW_PRE.sub("\n", _strip_prompt_wrappers(summary))
    text = _CODE.sub("\n", text)
    lines = [line for line in text.splitlines() if line.strip()]
    question, options = "", []
    for index in range(len(lines) - 1, -1, -1):
        if found := _QUESTION_END.findall(lines[index]):
            question = _clean(found[-1])
            for line in lines[index + 1:]:
                if match := _OPTION_LINE.match(line):
                    options.append(_clean(match[1]))
                elif options:
                    break
            if not options:
                for line in reversed(lines[:index]):
                    if match := _OPTION_LINE.match(line):
                        options.insert(0, _clean(match[1]))
                    elif options:
                        break
            break
    if not question:
        return ""
    options = [option for option in options if option]
    return question + (f"（可选：{' / '.join(options)}）" if options else "")


def _strip_prompt_wrappers(value):
    text = str(value or "")
    text = _WRAPPER_TAG.sub(" ", text)
    text = _USER_WRAPPER.sub(" ", text)
    text = text.strip()
    return _SPEAKER_PREFIX.sub(r"\1", _DSH_PREFIX.sub("", text)).strip()


def _clean_coding_prose(raw: str) -> str:
    text = _without_json(raw)
    text = _INTERNAL.sub(" ", text)
    text = _FORMAT.sub(" ", text)
    text = re.sub(r"⚠\ufe0f?", "", text)
    return " ".join(text.split()).strip(" ·")


def _clean_question_text(value) -> str:
    raw = _RAW_PRE.sub("\n", _strip_prompt_wrappers(value))
    lines = [cleaned for ln in raw.splitlines() if (cleaned := _clean(ln))]
    return "\n".join(lines).strip()


def _split_coding_body_blocks(blocks: list[tuple]) -> tuple[list[tuple], list[tuple]]:
    plains = [render_block(b, inside_blockquote=False)[1] for b in blocks]
    chars = [len(p) if b[0] != "blank" else 0 for b, p in zip(blocks, plains)]
    lines = [(p.count("\n") + 1) if (b[0] != "blank" and p) else (1 if b[0] == "blank" else 0)
             for b, p in zip(blocks, plains)]
    if sum(chars) <= CODING_BODY_VISIBLE_CHARS and sum(lines) <= CODING_BODY_VISIBLE_LINES:
        return blocks, []

    vis_c = 0
    vis_l = 0
    seen_body = False
    split_idx: int | None = None
    for idx, block in enumerate(blocks):
        next_c = vis_c + chars[idx]
        next_l = vis_l + lines[idx]
        if seen_body and (next_c > CODING_BODY_VISIBLE_CHARS or next_l > CODING_BODY_VISIBLE_LINES):
            split_idx = idx
            break
        vis_c = next_c
        vis_l = next_l
        if block[0] not in ("blank", "italic", "heading", "table_header"):
            seen_body = True

    if split_idx is None:
        return blocks, []

    visible = list(blocks[:split_idx])
    folded = list(blocks[split_idx:])
    while visible and visible[-1][0] in ("blank", "heading", "table_header"):
        popped = visible.pop()
        if popped[0] != "blank":
            folded.insert(0, popped)
    while folded and folded[0][0] == "blank":
        folded.pop(0)
    if not visible or not any(b[0] not in ("blank", "italic") for b in visible):
        return blocks, []
    folded_chars = sum(len(render_block(b, inside_blockquote=False)[1]) for b in folded if b[0] != "blank")
    if folded_chars < CODING_BODY_MIN_FOLD_CHARS:
        return blocks, []
    return visible, folded


def _item(row):
    if isinstance(row, Mapping):
        label = _clean(_pick(row, "title", "name", "label"))
        detail = _clean(_pick(row, "summary", "text", "detail", "content", "body"))
        return " · ".join(dict.fromkeys(filter(None, (label, detail))))
    return _clean(row)


def coding_notice(*, provider, session_id, project, title, status, host):
    """Core 已归档的 notice.facts 用具名字段携带编程事件，不依赖卡片的显示格式。"""
    return DecisionNotice(title=title, source=provider, facts=[
        f"session_id={session_id}", f"project={project}", f"status={status}", f"host={host}",
    ]).model_dump(mode="json")


def coding_fields(event):
    notice = (event.get("payload") or {}).get("notice") or {}
    fields = dict(item.split("=", 1) for item in notice.get("facts", []) if "=" in item)
    return {**fields, "provider": notice.get("source"), "title": notice.get("title", "")}


def render_coding_session(
    provider,
    title,
    summary,
    *,
    project="",
    host="",
    user_message="",
    needs_input=False,
    in_progress=False,
    merged_count=1,
    prior_notes=(),
    items=None,
    at=None,
) -> tuple[str, str]:
    provider = _clean(provider)
    provider = _PROVIDER.get(provider.lower(), provider) or "编程助手"
    project_clean = _clean(project)
    host_clean = _clean(host)
    full_heading = _clean(_strip_prompt_wrappers(title))
    heading = full_heading
    if not heading:
        heading = f"{project_clean} · 会话更新" if project_clean else "编程会话更新"

    question = _clean_question_text(user_message)
    question_key = " ".join(question.split()).rstrip("…。.？?！!").casefold()
    heading_key = (full_heading or heading).rstrip("…。.？?！!").casefold()
    if question_key and (question_key in {"继续", "继续吧", "好的", "确认", "ok", "go ahead"}
                         or question_key == heading_key or heading_key.endswith(" · " + question_key)
                         or question_key.startswith(heading_key) and len(question_key) - len(heading_key) < 5):
        question = ""
    question = trim_text(question, CODING_QUESTION_MAX_CHARS)

    blocks = []
    if summary is not None and not isinstance(summary, (Mapping, list, tuple, set)):
        cleaned_summary = _RAW_PRE.sub("\n", _strip_prompt_wrappers(summary))
        blocks = parse_markdown_blocks(
            cleaned_summary,
            prose_cleaner=_clean_coding_prose,
            code_cleaner=lambda ln: _INTERNAL.sub(" ", ln.rstrip()),
            max_code_lines=14,
            max_code_chars=520,
        )
    if not blocks and items:
        blocks = [("bullet", 0, line) for raw in _rows(items) if (line := _item(raw))]
    if not blocks:
        fallback = "会话等待回复。" if needs_input else "任务仍在进行。" if in_progress else "会话已完成。"
        blocks = [("text", fallback)]

    notes = list(dict.fromkeys(_clean(_strip_prompt_wrappers(note)) for note in _rows(prior_notes)))
    latest_text = _strip_prompt_wrappers(summary)
    notes = [note for note in notes if note and note not in latest_text]
    if notes:
        blocks = [("italic", "此前 · " + note) for note in notes] + [("blank",)] + blocks
    suggestion = (f"需要你决定：{blocker}" if (blocker := coding_blocker(summary)) else
                  f"{provider} 在等你回复才能继续。") if needs_input else ""
    meta = [provider, *filter(None, (project_clean, host_clean)), f"{(at or now()):%H:%M}"]
    if isinstance(merged_count, int) and merged_count > 1:
        meta.append(f"更新 {merged_count} 轮")
    metadata = " · ".join(meta)
    status = "❓" if needs_input else "⏳" if in_progress else "✅"
    heading = f"{status} {heading}"

    header_html = f"<b>{escape(heading, quote=False)}</b>\n<i>{escape(metadata, quote=False)}</i>"
    plain_head = f"{heading}\n{metadata}"
    if question:
        q_expandable = len(question) > CODING_QUESTION_EXPANDABLE_CHARS or question.count("\n") >= 2
        q_open = "<blockquote expandable>" if q_expandable else "<blockquote>"
        header_html += f"\n\n{q_open}{escape(question, quote=False)}</blockquote>"
        plain_head += f"\n\n↳ {question}"

    overhead = utf16_len(header_html) + (utf16_len(escape(suggestion, quote=False)) + 2 if suggestion else 0) + 64
    body_budget = max(400, 3750 - overhead)

    visible_blocks, folded_blocks = _split_coding_body_blocks(blocks)
    if not folded_blocks:
        body_html, body_plain, _, _ = render_blocks_to_telegram_html(
            visible_blocks, max_html_utf16=body_budget, inside_blockquote=False,
        )
    else:
        visible_budget = min(body_budget, max(240, body_budget - 120))
        visible_html, visible_plain, _, visible_truncated = render_blocks_to_telegram_html(
            visible_blocks, max_html_utf16=visible_budget, inside_blockquote=False,
        )
        tail_overhead = len("\n\n<blockquote expandable></blockquote>")
        tail_budget = body_budget - utf16_len(visible_html) - tail_overhead
        if not visible_truncated and tail_budget >= 120:
            folded_html, folded_plain, _, _ = render_blocks_to_telegram_html(
                folded_blocks, max_html_utf16=tail_budget, inside_blockquote=True,
            )
            if folded_html.strip():
                body_html = f"{visible_html}\n\n<blockquote expandable>{folded_html}</blockquote>"
                body_plain = f"{visible_plain}\n\n{folded_plain}"
            else:
                body_html, body_plain = visible_html, visible_plain
        else:
            body_html, body_plain, _, _ = render_blocks_to_telegram_html(
                visible_blocks, max_html_utf16=body_budget, inside_blockquote=False,
            )

    html_text = f"{header_html}\n\n{body_html}"
    plain_blocks = [plain_head, body_plain]
    if suggestion:
        html_text += "\n\n" + escape(suggestion, quote=False)
        plain_blocks.append(suggestion)
    return html_text, "\n\n".join(plain_blocks)


_NOON_COLUMNS = {"ai": "AI", "ic": "IC", "robotics": "机器人"}


def _clean_noon_title(value):
    title = _clean(value)
    if not title:
        return ""
    title = re.sub(r"^\d{4}-\d{2}-\d{2}\s*[-—–:：]\s*", "", title)
    title = re.sub(r"^\d{1,2}[·./-]\d{1,2}\s*[-—–:：]\s*", "", title)
    title = re.sub(r"^(?:AI|IC|机器人)\s*(?:午报|周报|周总结)[：:]\s*", "", title)
    return f"《{title}》" if title else ""


def render_noon_digest(date, columns, *, ai_sources=None, at=None, bundle=None) -> tuple[str, str]:
    bundle = bundle or {}
    warning = {
        "pending": "合稿结果待确认",
        "conflict": "合稿与已有草稿冲突",
        "failed": "合稿失败",
    }.get(bundle.get("status"))
    order = (bundle.get("order") or []) if bundle.get("verified") and not warning else []
    bullets = []
    if warning:
        error = _clean(bundle.get("error"))
        detail = error or warning
        if "人工核查" not in detail:
            detail = detail.rstrip("。") + "，请人工核查微信草稿箱。"
        bullets.append(detail)
    elif order:
        labels = " → ".join(_NOON_COLUMNS.get(key, key) for key in order)
        bullets.append(f"合稿顺序（头条在前）：{labels}")
        if reason := _clean(bundle.get("reason")):
            bullets.append(f"排序理由：{reason}")
    if bundle.get("missing"):
        bullets.append("缺失栏目：" + "、".join(_NOON_COLUMNS.get(key, key) for key in bundle["missing"]))

    day = date.strftime("%m-%d") if isinstance(date, Date) else _clean(date)
    if isinstance(columns, Mapping) and any(
        isinstance(v, Mapping) and "status" in v for v in columns.values()
    ):
        ordered = [k for k in ("ai", "ic", "robotics") if k in columns] + [
            k for k in columns if k not in _NOON_COLUMNS
        ]
        ordered = [key for key in order if key in columns] + [key for key in ordered if key not in order]
        failed = False
        for key in ordered:
            entry = columns.get(key) or {}
            label = _NOON_COLUMNS.get(str(key), _clean(key) or str(key))
            if isinstance(entry, Mapping) and entry.get("status") == "success":
                bullets.append(f"{label}：已进草稿箱{_clean_noon_title(entry.get('title'))}")
            else:
                failed = True
                reason = _clean(entry.get("reason") if isinstance(entry, Mapping) else entry) or "到截止时间仍未完成"
                if warning and reason == error:
                    bullets.append(f"{label}：未产出")
                else:
                    bullets.append(f"{label}：未产出（{reason}）")
        suggestion = ""
        if isinstance(ai_sources, Mapping) and ai_sources.get("status") in {"degraded", "insufficient"}:
            status_zh = "降级" if ai_sources.get("status") == "degraded" else "不足"
            gaps = "；".join(filter(None, map(_clean, _rows(ai_sources.get("gaps")))))
            suggestion = f"AI 午报采集{status_zh}" + (f"：{gaps}" if gaps else "，请留意信源状态。")
        elif failed and not warning:
            suggestion = "请查看未产出栏目并确认是否需要补发。"
        return render_card(f"午报 · {day}" if day else "午报", bullets or ["暂无新事项。"],
                           suggestion=suggestion, source="午报汇总", alert=failed or bool(warning), at=at)
    if isinstance(columns, Mapping):
        columns = [{"label": key, "summary": "；".join(filter(None, map(_item, _rows(value))))}
                   for key, value in columns.items()]
    bullets.extend(filter(None, map(_item, _rows(columns))))
    sources = "、".join(filter(None, map(_item, ai_sources.keys() if isinstance(ai_sources, Mapping)
                                        else _rows(ai_sources))))
    return render_card(f"午间速览 · {day}" if day else "午间速览", bullets or ["暂无新事项。"], alert=bool(warning),
                       source=f"午间汇总 · {sources}" if sources else "午间汇总", at=at)


def render_mail_alert(account_label, subject, summary, *, sender="", at_str="", is_otp=False, at=None) -> tuple[str, str]:
    account = _clean(account_label)
    details = " · ".join(filter(None, (_clean(sender), _clean(at_str))))
    title = f"{'验证码邮件' if is_otp else '新邮件'} · {_clean(subject) or '无主题'}"
    return render_card(title, (summary, details), source=f"邮件 · {account}" if account else "邮件", at=at)


def render_agenda_reminder(title, hhmm, *, location="", at=None) -> tuple[str, str]:
    time, place = _clean(hhmm), _clean(location)
    return render_card(f"日程提醒 · {_clean(title) or '待办日程'}",
                       (f"时间 {time}" if time else "", f"地点 {place}" if place else ""), source="日程", at=at)


def _clean_tg_prose_minimal(raw: str) -> str:
    text = _INTERNAL.sub(" ", raw)
    text = _FORMAT.sub(" ", text)
    return " ".join(text.split())


def markdown_to_telegram_html(text: str, *, max_html_utf16: int = 3800) -> tuple[str, str]:
    """Convert light Markdown (headings, bold, code, lists, pipe tables) into safe Telegram HTML + plain text."""
    source = str(text or "").strip()
    if not source:
        return "", ""
    blocks = parse_markdown_blocks(source, prose_cleaner=_clean_tg_prose_minimal)
    if not blocks:
        clean = render_inline_telegram_html(_clean_tg_prose_minimal(source))[1]
        return escape(clean, quote=False), clean
    html_text, plain_text, _, _ = render_blocks_to_telegram_html(blocks, max_html_utf16=max_html_utf16)
    return html_text, plain_text
