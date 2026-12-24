#!/usr/bin/env python3
"""Periodic watchdog for configured systemd user/system services."""
from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from http.client import HTTPConnection, HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
import sqlite3
from contextlib import closing
import subprocess
import sys
from tempfile import NamedTemporaryFile
import time
from typing import Callable, Sequence
from urllib.parse import urlsplit

DEFAULT_STATE_DIR = Path.home() / ".local/state/hypo-agent-watchdog"
CORE_UNIT = "hypo-bot-core.service"
DEFAULT_CORE_HEALTH_URL = "http://127.0.0.1:18420/openapi.json"
LIVENESS_THRESHOLD = 3

COOLDOWN_SCHEDULE: tuple[int, ...] = (300, 900, 1800)  # 5m -> 15m -> 30m cap forever
MAX_LOG_BYTES = 1024 * 1024
SYSTEMCTL_SCOPES = ("user", "system")


@dataclass
class WatchdogResult:
    paused: bool = False
    recovered: list[str] = field(default_factory=list)
    unhealthy_slots: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    dry_run_planned: list[str] = field(default_factory=list)
    cooldown_skipped: list[str] = field(default_factory=list)
    cleared: list[str] = field(default_factory=list)
    log_lines: list[str] = field(default_factory=list)


def resolve_scope(scope: str | None = None) -> str:
    raw = scope if scope is not None else os.environ.get("HYPO_WATCHDOG_SYSTEMCTL_SCOPE", "user")
    normalized = (raw or "user").strip().lower()
    if normalized not in SYSTEMCTL_SCOPES:
        raise ValueError(f"invalid systemctl scope: {raw!r} (expected 'user' or 'system')")
    return normalized


def build_systemctl_cmd(args: Sequence[str], *, scope: str | None = None) -> list[str]:
    prefix = ["systemctl", "--user"] if resolve_scope(scope) == "user" else ["systemctl"]
    return [*prefix, *args]


def _run_systemctl(
    args: Sequence[str],
    *,
    timeout: int = 30,
    scope: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        build_systemctl_cmd(args, scope=scope),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _http_probe(url: str, *, timeout: float) -> int:
    endpoint = urlsplit(url)
    if endpoint.scheme not in ("http", "https") or not endpoint.hostname:
        raise ValueError("invalid Core health URL")
    connection = HTTPSConnection if endpoint.scheme == "https" else HTTPConnection
    with closing(connection(endpoint.hostname, endpoint.port, timeout=timeout)) as conn:
        path = (endpoint.path or "/") + ("?" + endpoint.query if endpoint.query else "")
        conn.request("GET", path)
        return conn.getresponse().status


def parse_systemd_show(stdout: str) -> dict[str, dict[str, str]]:
    """Parse multi-unit output from `systemctl show` into a unit->props dict."""
    rows: dict[str, dict[str, str]] = {}
    for block in stdout.strip().split("\n\n"):
        if not block.strip():
            continue
        row: dict[str, str] = {}
        for line in block.splitlines():
            key, sep, value = line.partition("=")
            if sep:
                row[key] = value
        unit_id = row.get("Id")
        if unit_id:
            rows[unit_id] = row
    return rows


def load_state(state_file: Path) -> dict:
    """Load persisted backoff state; treat missing or invalid JSON as empty."""
    if not state_file.exists():
        return {"units": {}}
    try:
        raw = json.loads(state_file.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("units"), dict):
            return raw
    except (OSError, ValueError):
        pass
    return {"units": {}}


def save_state(state_file: Path, state: dict) -> None:
    """Atomically persist backoff state under 0700 directory permissions."""
    state_file.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(state_file.parent, 0o700)
    payload = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    with NamedTemporaryFile("w", dir=state_file.parent, encoding="utf-8", delete=False) as tmp:
        tmp.write(payload)
        tmp_path = Path(tmp.name)
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, state_file)


def append_logs(log_file: Path, lines: Sequence[str]) -> None:
    """Append timestamped log lines with simple single-file size rotation."""
    if not lines:
        return
    log_file.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(log_file.parent, 0o700)
    if log_file.exists() and log_file.stat().st_size > MAX_LOG_BYTES:
        backup = log_file.with_suffix(log_file.suffix + ".1")
        os.replace(log_file, backup)
    stamp = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
    with log_file.open("a", encoding="utf-8") as handle:
        for line in lines:
            handle.write(f"[{stamp}] {line}\n")
    os.chmod(log_file, 0o600)


def cooldown_for_attempt(attempt: int) -> int:
    index = min(max(attempt, 1) - 1, len(COOLDOWN_SCHEDULE) - 1)
    return COOLDOWN_SCHEDULE[index]


def _failure_reason(row: dict[str, str]) -> str | None:
    load_state_val = row.get("LoadState")
    active = row.get("ActiveState")
    result = row.get("Result")
    if load_state_val != "loaded":
        return None
    if active in {"active", "activating", "reloading", "deactivating"}:
        return None
    if active == "failed":
        return f"active=failed result={result or 'unknown'}"
    if result == "start-limit-hit":
        return f"result=start-limit-hit active={active or 'unknown'}"
    return None


def run_watchdog(
    *,
    state_dir: Path = DEFAULT_STATE_DIR,
    state_file: Path | None = None,
    log_file: Path | None = None,
    core_db: Path | None = None,
    dry_run: bool = False,
    scope: str | None = None,
    now_fn: Callable[[], float] = time.time,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    http_probe: Callable[..., int] | None = None,
) -> tuple[int, WatchdogResult]:
    """Inspect monitored units and calmly recover failed or dropped services."""
    resolved_state_dir = state_dir.expanduser()
    resolved_state_file = (state_file or (resolved_state_dir / "state.json")).expanduser()
    resolved_log_file = (log_file or (resolved_state_dir / "watchdog.log")).expanduser()
    pause_file = resolved_state_dir / "pause"
    res = WatchdogResult()

    if pause_file.exists():
        res.paused = True
        msg = f"[PAUSED] pause sentinel present ({pause_file}); skipping checks"
        res.log_lines.append(msg)
        append_logs(resolved_log_file, res.log_lines)
        return 0, res

    try:
        resolved_scope = resolve_scope(scope)
    except ValueError as exc:
        msg = f"[ERROR] {exc}"
        res.log_lines.append(msg)
        append_logs(resolved_log_file, res.log_lines)
        return 1, res
    if runner is None or runner is _run_systemctl:
        runner = partial(_run_systemctl, scope=resolved_scope)
    probe = _http_probe if http_probe is None else http_probe

    core_unit = os.environ.get("HYPO_WATCHDOG_CORE_UNIT") or CORE_UNIT
    monitored_units = tuple(os.environ.get("HYPO_WATCHDOG_UNITS", "").split()) or (core_unit,)
    show_args = [
        "show",
        "--no-pager",
        "-p",
        "Id,LoadState,ActiveState,SubState,Result,InvocationID",
        *monitored_units,
    ]
    try:
        show_proc = runner(show_args, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        msg = f"[ERROR] systemctl show failed: {exc}"
        res.log_lines.append(msg)
        append_logs(resolved_log_file, res.log_lines)
        return 1, res

    units = parse_systemd_show(show_proc.stdout)
    if not units:
        err = (show_proc.stderr or "").strip() or f"rc={show_proc.returncode}"
        msg = f"[ERROR] systemctl show returned no unit data ({err})"
        res.log_lines.append(msg)
        append_logs(resolved_log_file, res.log_lines)
        return 1, res

    state = load_state(resolved_state_file)
    unit_state = state.setdefault("units", {})
    dirty = False
    now = now_fn()

    for unit in monitored_units:
        row = units.get(unit)
        if not row or row.get("LoadState") != "loaded":
            continue
        active = row.get("ActiveState")
        sub_state = row.get("SubState")
        prev = unit_state.get(unit) or {}
        reason = _failure_reason(row)
        action = "start"
        if unit == core_unit and active == "active":
            data_dir = Path(os.environ.get("HYPO_AGENT_DATA_DIR") or "~/.local/share/hypo-agent")
            db_path = core_db or Path(os.environ.get("HYPO_AGENT_DB_PATH") or data_dir / "core.db")
            if db_path.expanduser().is_file():
                try:
                    uri = db_path.expanduser().resolve().as_uri() + "?mode=ro"
                    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
                        slots = db.execute(
                            "SELECT key, value FROM meta WHERE key GLOB 'duty:slot:*' "
                            "AND json_extract(value, '$.consecutive_failures') >= ?", (LIVENESS_THRESHOLD,))
                        for key, raw in slots:
                            health = json.loads(raw)
                            slot = key.removeprefix("duty:slot:")
                            res.unhealthy_slots.append(slot)
                            res.log_lines.append(f"[BUSINESS_UNHEALTHY] {unit} active slot={slot} "
                                f"consecutive_failures={health['consecutive_failures']} "
                                f"last_output_at={health.get('last_output_at')} error={health.get('last_error')}")
                except (OSError, ValueError, sqlite3.Error) as exc:
                    res.log_lines.append(f"[ERROR] duty slot health unavailable ({type(exc).__name__})")
            else:
                res.log_lines.append("[SKIP] duty slot health skipped: core.db not found, "
                                     "set --core-db, HYPO_AGENT_DB_PATH or HYPO_AGENT_DATA_DIR")
            invocation_id = (row.get("InvocationID") or "").strip()
            url = os.environ.get("HYPO_WATCHDOG_CORE_URL") or os.environ.get("HYPO_AGENT_CORE_HEALTH_URL") or DEFAULT_CORE_HEALTH_URL
            try:
                status = probe(url, timeout=5)
            except (OSError, HTTPException, ValueError) as exc:
                status = None
                probe_detail = type(exc).__name__
            else:
                probe_detail = f"HTTP {status}"
            if status != 200:
                if invocation_id and invocation_id != prev.get("liveness_invocation_id"):
                    prev["liveness_failures"] = 0
                    prev["liveness_invocation_id"] = invocation_id
                count = int(prev.get("liveness_failures") or 0) + 1
                prev["liveness_failures"] = count
                unit_state[unit] = prev
                dirty = True
                if count < LIVENESS_THRESHOLD:
                    res.log_lines.append(f"[UNHEALTHY] {unit} liveness probe {count}/{LIVENESS_THRESHOLD} failed ({probe_detail})")
                    continue
                reason = f"liveness probe failed {count} times while active ({probe_detail})"
                action = "restart"
                res.log_lines.append(f"[STUCK] {unit}: {reason}")
        elif unit == core_unit and "liveness_failures" in prev:
            del prev["liveness_failures"]
            prev.pop("liveness_invocation_id", None)
            if not prev:
                del unit_state[unit]
            dirty = True

        if active == "active" and reason is None and (unit == core_unit or sub_state != "auto-restart"):
            if unit in unit_state:
                del unit_state[unit]
                dirty = True
                res.cleared.append(unit)
                res.log_lines.append(f"[HEALTHY] {unit} is active; cleared backoff state")
            continue

        if reason is None:
            continue

        next_allowed = float(prev.get("next_allowed_ts") or 0.0)
        if now < next_allowed:
            remaining = max(1, int(round(next_allowed - now)))
            res.cooldown_skipped.append(unit)
            res.log_lines.append(
                f"[COOLDOWN] {unit} ({reason}); next retry in {remaining}s (attempts={prev.get('attempts', 0)})"
            )
            continue

        attempt = int(prev.get("attempts") or 0) + 1
        delay = cooldown_for_attempt(attempt)

        if dry_run:
            res.dry_run_planned.append(unit)
            plan = "reset-failed and start" if action == "start" else action
            res.log_lines.append(
                f"[DRY-RUN] would {plan} {unit} ({reason}, attempt={attempt}, next_cooldown={delay}s)"
            )
            continue

        try:
            if action == "start":
                reset_proc = runner(["reset-failed", unit], timeout=15)
                if reset_proc.returncode != 0:
                    reset_err = (reset_proc.stderr or "").strip().splitlines()
                    reset_tail = f": {reset_err[-1]}" if reset_err else ""
                    res.log_lines.append(
                        f"[WARN] reset-failed {unit} rc={reset_proc.returncode}{reset_tail}"
                    )
            action_proc = runner([action, unit], timeout=30)
            rc = action_proc.returncode
            stderr_msg = (action_proc.stderr or "").strip().splitlines()
            err_tail = stderr_msg[-1] if stderr_msg else ""
        except (OSError, subprocess.SubprocessError) as exc:
            rc = 1
            err_tail = str(exc)

        unit_state[unit] = {
            **prev,
            "attempts": attempt,
            "last_attempt_ts": now,
            "next_allowed_ts": now + delay,
        }
        dirty = True

        if rc == 0:
            res.recovered.append(unit)
            res.log_lines.append(
                f"[RECOVERED] {unit} {action}ed ({reason}, attempt={attempt}, next_cooldown={delay}s)"
            )
        else:
            res.failed.append(unit)
            detail = f": {err_tail}" if err_tail else ""
            res.log_lines.append(
                f"[ERROR] failed to {action} {unit} rc={rc} ({reason}, attempt={attempt}, next_cooldown={delay}s){detail}"
            )

    if dirty and not dry_run:
        save_state(resolved_state_file, state)

    if not res.log_lines:
        prefix = "[DRY-RUN] " if dry_run else ""
        res.log_lines.append(f"{prefix}[OK] checked {len(monitored_units)} units; 0 recoveries needed")

    append_logs(resolved_log_file, res.log_lines)
    return int(bool(res.unhealthy_slots or res.failed)), res


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Hypo-Agent calm periodic systemd user/system watchdog")
    parser.add_argument("--dry-run", action="store_true", help="Report planned actions without modifying state or units")
    parser.add_argument("--scope", choices=SYSTEMCTL_SCOPES, default=None,
                        help="systemd scope ('user' or 'system'; overrides HYPO_WATCHDOG_SYSTEMCTL_SCOPE)")
    parser.add_argument("--system", dest="scope", action="store_const", const="system",
                        help="Shorthand for --scope system")
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR, help="Directory for pause sentinel, state.json, and watchdog.log")
    parser.add_argument("--state-file", type=Path, default=None, help="Override path to state JSON file")
    parser.add_argument("--log-file", type=Path, default=None, help="Override path to watchdog log file")
    parser.add_argument("--core-db", type=Path, help="Core database containing Duty slot health")
    args = parser.parse_args(argv)

    rc, result = run_watchdog(
        state_dir=args.state_dir,
        state_file=args.state_file,
        core_db=args.core_db,
        log_file=args.log_file,
        dry_run=args.dry_run,
        scope=args.scope,
    )
    for line in result.log_lines:
        print(line)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
