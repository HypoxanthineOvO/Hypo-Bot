"""Channel failover state machine for tiered inbound standby (e.g. qq -> qqbot)."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from typing import Callable

import httpx

log = logging.getLogger(__name__)

PROBE_TIMEOUT_S = 2.0
MIN_LOOP_SLEEP_S = 0.05
MAX_LOOP_SLEEP_S = 30.0
FAILOVER_ATTENTION = "failover_suppressed"
FAILOVER_SUPPRESSED_REASON = "第一梯队主力渠道在线，本条共群消息仅记流水账"
HEALTHY_STATUSES = frozenset({"live", "catchup", "initial_import", "online", "healthy"})
UNHEALTHY_STATUSES = frozenset({
    "offline",
    "error",
    "circuit_open",
    "auth_required",
    "unavailable",
    "disconnected",
    "unknown",
})
IMMEDIATE_STATUSES = frozenset({"circuit_open", "kick_breaker", "offline", "error", "auth_required"})
IMMEDIATE_MARKERS = ("circuit_open", "kick_breaker")
MARKER_FIELDS = (
    "status",
    "state",
    "code",
    "error",
    "reason",
    "collection_state",
    "collection_error",
    "node_connection",
    "status_detail",
    "push_error",
)
STATUS_FIELDS = ("status", "state", "collection_state", "node_connection")


@dataclass
class _RuleState:
    state: str = "unknown"  # "unknown" | "primary_active" | "failover_active"
    primary_channel: str | None = None
    endpoint: str | None = None
    token: str | None = None
    last_probe_at: float | None = None
    last_healthy: bool | None = None
    last_reason: str = ""
    unhealthy_since: float | None = None
    healthy_since: float | None = None
    pending_notice: tuple[str, str] | None = None
    obs_seq: int = 0


def _contains_immediate_marker(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    lowered = value.strip().lower()
    for marker in IMMEDIATE_MARKERS:
        if marker in lowered:
            return marker
    return None


def _evaluate_health_payload(payload: object) -> tuple[bool, bool, str]:
    """Return (healthy, immediate_failover, reason) for an adapter health JSON body."""
    if not isinstance(payload, dict):
        return False, False, "invalid_health_payload"
    if payload.get("circuit_open") is True:
        return False, True, "circuit_open"
    for field in MARKER_FIELDS:
        marker = _contains_immediate_marker(payload.get(field))
        if marker:
            return False, True, f"{field}={marker}"
    if payload.get("offline") is True:
        return False, True, "offline"
    if payload.get("online") is False:
        return False, False, "online=false"
    for field in STATUS_FIELDS:
        value = payload.get(field)
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in UNHEALTHY_STATUSES:
                return False, lowered in IMMEDIATE_STATUSES, f"{field}={lowered}"
    if payload.get("ok") is False:
        return False, False, "ok=false"
    if payload.get("ok") is True:
        return True, False, "ok"
    return False, False, "missing_ok"


def _normalize_place_key(place_key: str) -> tuple[str, str] | None:
    """Return (channel_id, place_id) with an optional leading 'group:' stripped."""
    if not place_key or ":" not in place_key:
        return None
    channel_id, raw_place_id = place_key.split(":", 1)
    channel_id = channel_id.strip()
    place_id = raw_place_id.strip()
    if place_id.startswith("group:"):
        place_id = place_id.removeprefix("group:").strip()
    if not channel_id or not place_id:
        return None
    return channel_id, place_id


def _matches_shared_place(rule, place_key: str) -> bool:
    target = _normalize_place_key(place_key)
    if target is None or target[0] != rule.secondary_channel:
        return False
    for entry in rule.shared_places:
        if _normalize_place_key(entry) == target:
            return True
    return False


def _channel_by_id(cfg, channel_id: str):
    return next((c for c in cfg.channels.channels if c.id == channel_id), None)


def _channel_label(cfg, channel_id: str) -> str:
    channel = _channel_by_id(cfg, channel_id)
    title = (getattr(channel, "title", None) or "").strip() if channel is not None else ""
    return title or channel_id


def _rules_signature(cfg) -> tuple:
    rules = getattr(cfg.routing, "channel_failover", ()) or ()
    return tuple(
        (
            rule.name,
            rule.primary_channel,
            rule.secondary_channel,
            rule.probe_interval_s,
            rule.unhealthy_after_s,
            rule.recover_after_s,
            rule.notify_owner,
            tuple(rule.shared_places),
        )
        for rule in rules
    )


class ChannelFailover:
    """Tracks primary channel health per rule and decides whether secondary traffic is suppressed."""

    def __init__(self, ctx, *, clock: Callable[[], float] | None = None, probe_timeout_s: float = PROBE_TIMEOUT_S):
        self.ctx = ctx
        self._clock = clock or (lambda: self.ctx.now().timestamp())
        self._probe_timeout_s = probe_timeout_s
        self._states: dict[str, _RuleState] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._notice_tasks: set[asyncio.Task] = set()
        self._refresh_tasks: dict[str, asyncio.Task] = {}
        self._probe_task: asyncio.Task | None = None
        self._probe_wake = asyncio.Event()
        self._last_rules_sig: tuple | None = None
        self._stopped = False

    def _state(self, rule_name: str) -> _RuleState:
        state = self._states.get(rule_name)
        if state is None:
            state = _RuleState()
            self._states[rule_name] = state
        return state

    def _lock(self, rule_name: str) -> asyncio.Lock:
        lock = self._locks.get(rule_name)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[rule_name] = lock
        return lock

    def _rules(self, cfg=None):
        config = cfg if cfg is not None else self.ctx.config.current
        return getattr(config.routing, "channel_failover", ()) or ()

    def state_for(self, rule_name: str) -> str | None:
        state = self._states.get(rule_name)
        return state.state if state is not None else None

    def background_running(self) -> bool:
        return self._probe_task is not None and not self._probe_task.done()

    def _reset_if_identity_changed(self, rule, primary) -> _RuleState:
        endpoint = primary.endpoint if primary is not None else None
        token = primary.token if primary is not None else None
        state = self._states.get(rule.name)
        if state is None:
            state = _RuleState(primary_channel=rule.primary_channel, endpoint=endpoint, token=token)
            self._states[rule.name] = state
            return state
        if state.primary_channel != rule.primary_channel or state.endpoint != endpoint or state.token != token:
            new_state = _RuleState(
                primary_channel=rule.primary_channel,
                endpoint=endpoint,
                token=token,
                obs_seq=state.obs_seq + 1,
            )
            self._states[rule.name] = new_state
            return new_state
        return state

    def sync_background(self) -> None:
        """Start, stop, or wake the periodic probe task based on current channel_failover rules."""
        if self._stopped:
            return
        cfg = self.ctx.config.current
        rules = self._rules(cfg)
        sig = _rules_signature(cfg)
        changed = sig != self._last_rules_sig
        self._last_rules_sig = sig

        active_names = {rule.name for rule in rules}
        for stale in set(self._states) - active_names:
            self._states.pop(stale, None)
            self._locks.pop(stale, None)
            task = self._refresh_tasks.pop(stale, None)
            if task is not None and not task.done():
                task.cancel()

        if not rules:
            if self._probe_task is not None and not self._probe_task.done():
                self._probe_task.cancel()
            self._probe_task = None
            return

        if changed:
            self._probe_wake.set()
        if self._probe_task is not None and not self._probe_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._probe_task = loop.create_task(self._probe_loop())

    def start(self) -> None:
        self._stopped = False
        self.sync_background()

    async def stop(self) -> None:
        self._stopped = True
        tasks: list[asyncio.Task] = []
        if self._probe_task is not None:
            tasks.append(self._probe_task)
            self._probe_task = None
        tasks.extend(self._refresh_tasks.values())
        self._refresh_tasks.clear()
        tasks.extend(self._notice_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._notice_tasks.clear()

    async def _probe_loop(self) -> None:
        try:
            while not self._stopped:
                cfg = self.ctx.config.current
                rules = self._rules(cfg)
                if not rules:
                    return
                now = self._clock()
                next_wait = MAX_LOOP_SLEEP_S
                for rule in rules:
                    primary = _channel_by_id(cfg, rule.primary_channel)
                    state = self._reset_if_identity_changed(rule, primary)
                    unavailable_now = primary is None or not primary.enabled
                    due = (
                        unavailable_now
                        or state.state == "unknown"
                        or state.last_probe_at is None
                        or (now - state.last_probe_at) >= rule.probe_interval_s
                    )
                    if due:
                        try:
                            await self.evaluate(rule, cfg)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            log.exception("渠道兜底周期探测失败 rule=%s", rule.name)
                        now = self._clock()
                        state = self._state(rule.name)
                    remaining = (
                        rule.probe_interval_s
                        if state.last_probe_at is None
                        else max(MIN_LOOP_SLEEP_S, rule.probe_interval_s - (now - state.last_probe_at))
                    )
                    next_wait = min(next_wait, max(MIN_LOOP_SLEEP_S, remaining))
                self._probe_wake.clear()
                try:
                    await asyncio.wait_for(self._probe_wake.wait(), timeout=next_wait)
                except TimeoutError:
                    pass
        except asyncio.CancelledError:
            raise
        finally:
            if self._probe_task is asyncio.current_task():
                self._probe_task = None

    def _schedule_refresh(self, rule, cfg) -> None:
        if self._stopped:
            return
        existing = self._refresh_tasks.get(rule.name)
        if existing is not None and not existing.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._refresh_one(rule, cfg))
        self._refresh_tasks[rule.name] = task
        task.add_done_callback(lambda done, name=rule.name: self._refresh_tasks.pop(name, None)
                               if self._refresh_tasks.get(name) is done else None)

    async def _refresh_one(self, rule, cfg) -> None:
        try:
            await self.evaluate(rule, cfg)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("渠道兜底触发刷新探测失败 rule=%s", rule.name)

    def report_primary_failure(self, channel_id: str, code: str, *, detail: str = "") -> None:
        """Invalidate cache on ordinary send failures; fail over immediately only on explicit breakers."""
        cfg = self.ctx.config.current
        rules = [rule for rule in self._rules(cfg) if rule.primary_channel == channel_id]
        if not rules:
            return
        normalized = (code or "").strip().lower()
        is_breaker = bool(_contains_immediate_marker(normalized) or _contains_immediate_marker(detail))
        now = self._clock()
        for rule in rules:
            primary = _channel_by_id(cfg, rule.primary_channel)
            state = self._reset_if_identity_changed(rule, primary)
            state.obs_seq += 1
            if not is_breaker:
                # Ordinary send errors never bypass debounce or trip cold-state unknown -> failover.
                state.last_probe_at = None
                self._schedule_refresh(rule, cfg)
                continue
            reason = f"failure:{normalized or 'unknown'}"
            transition = self._apply_observation(
                rule,
                state,
                healthy=False,
                immediate=True,
                reason=reason,
                now=now,
                cfg=cfg,
            )
            state.last_probe_at = now
            if transition is not None:
                self._dispatch_transition_notice(rule, state, *transition)

    def report_primary_status(self, channel_id: str, status: str, *, detail: str = "") -> None:
        """Refresh failover state immediately when an account.status event is observed."""
        cfg = self.ctx.config.current
        rules = [rule for rule in self._rules(cfg) if rule.primary_channel == channel_id]
        if not rules:
            return
        now = self._clock()
        normalized = (status or "").strip().lower()
        reason = f"status:{normalized or 'unknown'}"
        if normalized in HEALTHY_STATUSES and not _contains_immediate_marker(detail):
            healthy, immediate, keep_cache = True, False, True
        elif normalized in IMMEDIATE_STATUSES or _contains_immediate_marker(detail):
            healthy, immediate, keep_cache = False, True, True
        else:
            healthy, immediate, keep_cache = False, False, False
        for rule in rules:
            primary = _channel_by_id(cfg, rule.primary_channel)
            state = self._reset_if_identity_changed(rule, primary)
            state.obs_seq += 1
            transition = self._apply_observation(
                rule,
                state,
                healthy=healthy,
                immediate=immediate,
                reason=reason,
                now=now,
                cfg=cfg,
            )
            state.last_probe_at = now if keep_cache else None
            if transition is not None:
                self._dispatch_transition_notice(rule, state, *transition)

    def _resolve_place_kind(self, place_key: str, events) -> str | None:
        if events:
            for event in reversed(events):
                if event.place and event.place.kind:
                    return event.place.kind
        store = getattr(self.ctx, "store", None)
        if store is not None and getattr(store, "places", None) is not None:
            place = store.places.get(place_key)
            if place is not None:
                return place.kind
        return None

    async def should_suppress(self, batch, cfg=None, *, events=None) -> tuple[bool, str | None]:
        """Return (suppress, reason) for a group batch entering the switchboard pipeline."""
        config = cfg if cfg is not None else self.ctx.config.at(batch.config_version)
        rules = [rule for rule in self._rules(config) if _matches_shared_place(rule, batch.place_key)]
        if not rules:
            return False, None
        if self._resolve_place_kind(batch.place_key, events) != "group":
            return False, None
        any_failover = False
        for rule in rules:
            active_state = await self.evaluate(rule, config)
            if active_state == "failover_active":
                any_failover = True
        if any_failover:
            return False, None
        return True, FAILOVER_SUPPRESSED_REASON

    async def evaluate(self, rule, cfg=None) -> str:
        """Probe primary if cache expired, update the rule state machine, and return current state."""
        config = cfg if cfg is not None else self.ctx.config.current
        pending_notice: tuple[str, str] | None = None
        transition: tuple[str, str] | None = None
        result_state = "unknown"

        async with self._lock(rule.name):
            primary = _channel_by_id(config, rule.primary_channel)
            state = self._reset_if_identity_changed(rule, primary)
            if state.pending_notice is not None:
                pending_notice = state.pending_notice
                state.pending_notice = None

            unavailable_reason = (
                "channel_missing" if primary is None else "channel_disabled" if not primary.enabled else None
            )
            if unavailable_reason is not None:
                now = self._clock()
                state.obs_seq += 1
                state.last_probe_at = None
                transition = self._apply_observation(
                    rule,
                    state,
                    healthy=False,
                    immediate=True,
                    reason=unavailable_reason,
                    now=now,
                    cfg=config,
                )
                result_state = state.state
            else:
                now = self._clock()
                if (
                    state.state != "unknown"
                    and state.last_probe_at is not None
                    and (now - state.last_probe_at) < rule.probe_interval_s
                ):
                    result_state = state.state
                else:
                    captured_seq = state.obs_seq
                    healthy, immediate, reason = await self._probe(primary)
                    current_state = self._states.get(rule.name)
                    if current_state is state and state.obs_seq == captured_seq:
                        now = self._clock()
                        state.last_probe_at = now
                        transition = self._apply_observation(
                            rule,
                            state,
                            healthy=healthy,
                            immediate=immediate,
                            reason=reason,
                            now=now,
                            cfg=config,
                        )
                        result_state = state.state
                    elif current_state is not None:
                        result_state = current_state.state

        # Send owner notifications outside the rule lock so slow delivery never blocks other groups.
        if pending_notice is not None:
            await self._send_owner_notice(rule, *pending_notice)
        if transition is not None:
            await self._send_owner_notice(rule, *transition)
        return result_state

    async def _probe(self, primary) -> tuple[bool, bool, str]:
        if primary is None:
            return False, True, "channel_missing"
        if not primary.enabled:
            return False, True, "channel_disabled"
        base = primary.endpoint.rstrip("/")
        headers = {"Authorization": f"Bearer {primary.token}"}
        http = self.ctx.http_for(primary.endpoint)
        # Always prefer /v1/health/detail (carries live account status for both qq and channel_v1).
        paths = ("/v1/health/detail", "/v1/health")
        last_error = "probe_failed"
        for idx, path in enumerate(paths):
            try:
                response = await http.get(base + path, headers=headers, timeout=self._probe_timeout_s)
            except (httpx.TimeoutException, TimeoutError):
                return False, False, "timeout"
            except httpx.HTTPError as exc:
                return False, False, f"transport:{type(exc).__name__}"
            if response.status_code in (404, 405, 501) and idx + 1 < len(paths):
                continue
            if response.status_code != 200:
                last_error = f"http_{response.status_code}"
                try:
                    data = response.json()
                except ValueError:
                    return False, False, last_error
                _, immediate, reason = _evaluate_health_payload(data)
                return False, immediate, reason if immediate else last_error
            try:
                data = response.json()
            except ValueError:
                return False, False, "invalid_json"
            return _evaluate_health_payload(data)
        return False, False, last_error

    def _apply_observation(
        self,
        rule,
        state: _RuleState,
        *,
        healthy: bool,
        immediate: bool,
        reason: str,
        now: float,
        cfg,
    ) -> tuple[str, str] | None:
        previous = state.state
        state.last_healthy = healthy
        state.last_reason = reason

        if previous == "unknown":
            if healthy:
                state.state = "primary_active"
                state.healthy_since = now
                state.unhealthy_since = None
                self._log_transition(
                    rule, previous, state.state, reason, immediate=False,
                    summary=f"主力渠道「{_channel_label(cfg, rule.primary_channel)}」健康在线，共群由主力处理",
                )
                return None
            state.state = "failover_active"
            state.unhealthy_since = now
            state.healthy_since = None
            primary_label = _channel_label(cfg, rule.primary_channel)
            secondary_label = _channel_label(cfg, rule.secondary_channel)
            summary = f"首次检查主力渠道「{primary_label}」不可用，共群立即切换由「{secondary_label}」接替"
            self._log_transition(rule, previous, state.state, reason, immediate=True, summary=summary)
            notice = f"启动检查时主力渠道「{primary_label}」当前不可用，共群已先切换由「{secondary_label}」接替响应。"
            return (notice, f"{rule.name}:startup_failover") if rule.notify_owner else None

        if previous == "primary_active":
            if healthy:
                state.unhealthy_since = None
                state.healthy_since = state.healthy_since if state.healthy_since is not None else now
                return None
            state.healthy_since = None
            if state.unhealthy_since is None:
                state.unhealthy_since = now
            elapsed = now - state.unhealthy_since
            if not immediate and elapsed < rule.unhealthy_after_s:
                return None
            state.state = "failover_active"
            primary_label = _channel_label(cfg, rule.primary_channel)
            secondary_label = _channel_label(cfg, rule.secondary_channel)
            if immediate:
                summary = f"主力渠道「{primary_label}」异常或熔断（{reason}），共群立即切换由「{secondary_label}」接替"
                notice = f"主力渠道「{primary_label}」异常断开或触发熔断，共群已立即切换由「{secondary_label}」接替响应。"
            else:
                summary = f"主力渠道「{primary_label}」持续不可用（{reason}），共群切换由「{secondary_label}」接替"
                notice = f"主力渠道「{primary_label}」持续离线，共群已切换由「{secondary_label}」接替响应。"
            self._log_transition(rule, previous, state.state, reason, immediate=immediate, summary=summary)
            return (notice, f"{rule.name}:failover_active") if rule.notify_owner else None

        # previous == "failover_active"
        if not healthy:
            state.healthy_since = None
            if state.unhealthy_since is None:
                state.unhealthy_since = now
            return None
        state.unhealthy_since = None
        if state.healthy_since is None:
            state.healthy_since = now
        elapsed = now - state.healthy_since
        if elapsed < rule.recover_after_s:
            return None
        state.state = "primary_active"
        primary_label = _channel_label(cfg, rule.primary_channel)
        secondary_label = _channel_label(cfg, rule.secondary_channel)
        summary = f"主力渠道「{primary_label}」已恢复稳定在线，共群切回主力处理"
        self._log_transition(rule, previous, state.state, reason, immediate=False, summary=summary)
        notice = f"主力渠道「{primary_label}」已恢复稳定在线，共群已切回由「{primary_label}」处理，「{secondary_label}」重新静默待命。"
        return (notice, f"{rule.name}:primary_active") if rule.notify_owner else None

    def _log_transition(self, rule, from_state: str, to_state: str, reason: str, *,
                        immediate: bool, summary: str) -> None:
        config_version = getattr(self.ctx.config, "version", None)
        try:
            self.ctx.log(
                "system",
                "B4",
                "route",
                summary,
                outcome="ok",
                detail={
                    "failover_rule": rule.name,
                    "primary_channel": rule.primary_channel,
                    "secondary_channel": rule.secondary_channel,
                    "from_state": from_state,
                    "to_state": to_state,
                    "reason": reason,
                    "immediate": immediate,
                },
                config_version=config_version,
            )
        except Exception:
            log.exception("写入渠道兜底状态切换日志失败 rule=%s", rule.name)

    def _dispatch_transition_notice(self, rule, state: _RuleState, text: str, key: str) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            state.pending_notice = (text, key)
            return
        task = loop.create_task(self._send_owner_notice(rule, text, key))
        self._notice_tasks.add(task)
        task.add_done_callback(self._notice_tasks.discard)

    async def _send_owner_notice(self, rule, text: str, key: str) -> None:
        gate = getattr(self.ctx, "gate", None)
        if gate is None:
            return
        try:
            await gate.notify_owner("info", text, topic="渠道兜底", trace_id="system")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("渠道兜底状态通知发送失败 rule=%s transition=%s", rule.name, key)
