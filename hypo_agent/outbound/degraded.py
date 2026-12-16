"""补发仅到达控制台的本人通知。"""
import asyncio
import json
from datetime import datetime, timedelta

from hypo_agent.comms import VERBATIM_SEND_PREFIX
from hypo_agent.schema import (
    AdapterCapabilities, AdapterSent, AgentError, OwnerTarget, SendRequest, SendStatus,
    effective_speak_policy,
)
from .payload import prepare
from .routing import channel_for, destinations
from .transport import AdapterFailure, call

DEGRADED_NOTIFY_PREFIX = "degraded_notify:"
DEGRADED_REDELIVERY_MAX_AGE_S = 24 * 3600
DEGRADED_DELAY_PREFIX_AFTER_S = 300
DEGRADED_BACKOFF_SCHEDULE_S = (30, 60, 180, 300)
EXCLUDED_DEGRADED_PREFIXES = ("snd_gate_block_", "snd_ops_alert_console_")
DELAY_PREFIX = "（延迟补发）"


def delay_for_attempt(attempt: int, retry_interval_s: float) -> float:
    """Use 30s at enqueue, then index by the completed attempt count, capped at the last step."""
    index = min(max(attempt, 0), len(DEGRADED_BACKOFF_SCHEDULE_S) - 1)
    return max(retry_interval_s, DEGRADED_BACKOFF_SCHEDULE_S[index])


def is_verbatim(request: SendRequest) -> bool:
    return request.from_node == "core" and request.id.startswith(VERBATIM_SEND_PREFIX)


def _redeliver_id(request: SendRequest) -> str:
    if is_verbatim(request):
        return f"{VERBATIM_SEND_PREFIX}redeliver_{request.id.removeprefix(VERBATIM_SEND_PREFIX)}"
    return f"snd_redeliver_{request.id}"


def enqueue_degraded_notify(store, request, snapshot, now) -> bool:
    if (request.status != "sent" or request.kind != "notify_owner"
            or not isinstance(request.target, OwnerTarget)
            or not snapshot or not snapshot.get("degraded")
            or request.id.startswith(EXCLUDED_DEGRADED_PREFIXES)):
        return False

    payload = {
        "snd_id": request.id,
        "tier": request.target.owner_tier,
        "fallback_from": list(snapshot.get("fallback_from") or []),
        "created_at": now.isoformat(),
        "attempts": 0,
        "next_at": (now + timedelta(seconds=DEGRADED_BACKOFF_SCHEDULE_S[0])).isoformat(),
        "redeliver_id": _redeliver_id(request),
        "ambiguous": False,
        "last_route": None,
        "last_endpoint": None,
        "last_topic": None,
        "last_prefix_skipped": False,
        "frozen_posts": {},
    }
    cursor = store.db.execute("INSERT OR IGNORE INTO meta(key, value) VALUES(?, ?)",
        (DEGRADED_NOTIFY_PREFIX + request.id, json.dumps(payload, ensure_ascii=False)))
    return cursor.rowcount == 1


def build_redeliver_request(request, redeliver_id: str, *, delayed: bool) -> SendRequest:
    cloned = request.model_copy(deep=True, update={"id": redeliver_id})
    if delayed and not is_verbatim(request):
        for part in cloned.content:
            if part.type == "text" and part.text is not None:
                if not part.text.startswith(DELAY_PREFIX):
                    part.text = DELAY_PREFIX + part.text
                break
    return cloned


def _save_state(ctx, key, state):
    ctx.store.db.execute("UPDATE meta SET value=? WHERE key=?",
        (json.dumps(state, ensure_ascii=False), key))


def _defer(ctx, key, state, now):
    state["attempts"] += 1
    delay = delay_for_attempt(state["attempts"], ctx.config.current.runtime.retry_interval_s)
    state["next_at"] = (now + timedelta(seconds=delay)).isoformat()
    _save_state(ctx, key, state)


def _clear_ambiguity(ctx, key, state):
    state.update(ambiguous=False, last_route=None, last_endpoint=None, last_topic=None, last_prefix_skipped=False)
    _save_state(ctx, key, state)


def _confirm(ctx, key, request, state, route, channel_message_id, summary):
    now = ctx.now()
    topic = state.get("last_topic")
    if "last_topic" not in state:  # Older queue entries recorded the topic only during prepare().
        saved = ctx.store.db.execute("""SELECT json_extract(value, '$.topic') FROM meta
            WHERE key = ? AND json_extract(value, '$.place_key') = ?""",
            (f"outbound_topic:{state['redeliver_id']}", route)).fetchone()
        topic = saved[0] if saved else None
    actual_place = route
    if route.startswith("tg:") and route.count(":") == 1 and topic and topic.isascii() and topic.isdecimal():
        actual_place = f"{route}:{topic.lstrip('0') or '0'}"
    receipt = {
        "snd_id": request.id, "redeliver_id": state["redeliver_id"], "place_key": actual_place,
        "channel_id": actual_place.split(":", 1)[0], "channel_message_id": channel_message_id,
        "topic": topic, "at": now.isoformat(),
    }
    detail = {"phase": "redelivery", "degraded_redelivered": True, "route": route,
              "redeliver_id": state["redeliver_id"], "channel_message_id": channel_message_id}
    if (now - datetime.fromisoformat(state["created_at"])).total_seconds() >= DEGRADED_DELAY_PREFIX_AFTER_S:
        detail["delayed"] = True
    if state.get("last_prefix_skipped"):
        detail["delay_prefix_skipped"] = "exceeds_max_text_len"
    elif skipped := state.get("delay_prefix_skipped"):
        detail["delay_prefix_skipped"] = skipped
    with ctx.store.transaction():
        ctx.store.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
            (f"redeliver_receipt:{request.id}", json.dumps(receipt, ensure_ascii=False)))
        ctx.store.db.execute("DELETE FROM meta WHERE key=?", (key,))
        ctx.log(request.trace_id, "A4", "send", summary, outcome="ok", refs={"snd_id": request.id},
                detail=detail)
        ctx.behavior.queue_sent(request, actual_place, "redelivery", receipt_key=state["redeliver_id"],
                                channel_message_id=channel_message_id)


def _receipt_channel(ctx, state):
    _, _, channel = channel_for(ctx, state["last_route"])
    endpoint = state.get("last_endpoint")
    if (channel is not None and channel.enabled and channel.seen_from != "owner"
            and (endpoint is None or channel.endpoint == endpoint)):
        return channel
    return None


async def _query_redelivery(engine, state):
    ctx = engine.ctx
    channel = _receipt_channel(ctx, state)
    if channel is None:
        return None
    endpoint = channel.endpoint
    engine._capabilities.pop((channel.id, endpoint), None)
    try:
        caps = await call(ctx, channel, "GET", "/v1/capabilities", AdapterCapabilities)
        channel = _receipt_channel(ctx, state)
        if not caps.can_send or caps.read_only or channel is None or channel.endpoint != endpoint:
            return None
        receipt = await call(ctx, channel, "GET", f"/v1/send/{state['redeliver_id']}", SendStatus)
        # A legacy queue entry has no endpoint identity to verify a negative receipt against.
        if receipt.state == "not_seen" and not state.get("last_endpoint"):
            return None
        return receipt
    except AdapterFailure as exc:
        if exc.terminal:
            raise
        return None


def _skip_dry_run(engine, key, request, route):
    if not engine._is_dry_run_route(route):
        return False
    ctx = engine.ctx
    with ctx.store.transaction():
        ctx.store.db.execute("DELETE FROM meta WHERE key=?", (key,))
        ctx.log(request.trace_id, "E5", "gate", "演习模式，跳过降级外网补发", outcome="skipped",
                refs={"snd_id": request.id})
    return True


def _migrate_legacy_frozen(state: dict) -> tuple[dict, set[str]]:
    frozen_posts = state.setdefault("frozen_posts", {})
    blocked_adapters: set[str] = set()
    legacy_wires = state.get("frozen_wires") or {}
    if isinstance(legacy_wires, dict) and legacy_wires:
        grouped: dict[str, list[tuple[str, dict]]] = {}
        for wire_key, wire in legacy_wires.items():
            if "@" not in wire_key or ":" not in wire_key or not isinstance(wire, dict):
                continue
            route, _, endpoint = wire_key.rpartition("@")
            adapter_key = f"{route.split(':', 1)[0]}@{endpoint}"
            grouped.setdefault(adapter_key, []).append((route, wire))
        last_route = state.get("last_route")
        for adapter_key, items in grouped.items():
            if adapter_key in frozen_posts:
                continue
            if len(items) == 1:
                route, wire = items[0]
            else:
                matched = [item for item in items if item[0] == last_route]
                if len(matched) != 1:
                    blocked_adapters.add(adapter_key)
                    continue
                route, wire = matched[0]
            frozen_posts[adapter_key] = {
                "route": route,
                "wire": wire,
                "delayed": bool(state.get("frozen_delayed")),
                "prefix_skipped": bool(state.get("delay_prefix_skipped")),
            }
    return frozen_posts, blocked_adapters


async def _try_routes(engine, key, request, state, routes, *, delayed):
    ctx = engine.ctx
    base_request = build_redeliver_request(request, state["redeliver_id"], delayed=False)
    # Check text length on the rendered or frozen wire, where it matches the adapter input.
    check_request = base_request.model_copy(update={"content": [part for part in base_request.content if part.type != "text"]})
    frozen_posts, blocked_adapters = _migrate_legacy_frozen(state)
    tried_adapters = set(blocked_adapters)

    for route in routes:
        _, _, probe_channel = channel_for(ctx, route)
        if probe_channel is None:
            continue
        endpoint = probe_channel.endpoint
        adapter_key = f"{probe_channel.id}@{endpoint}"
        if adapter_key in tried_adapters:
            continue

        saved = frozen_posts.get(adapter_key)
        if saved is not None:
            tried_adapters.add(adapter_key)
            effective_route = saved["route"]
        else:
            effective_route = route

        if _skip_dry_run(engine, key, request, effective_route):
            return True
        if saved is None and effective_speak_policy(ctx.store.places.get(effective_route)) == "silent":
            continue
        _, _, channel = channel_for(ctx, effective_route)
        if (channel is None or channel.endpoint != endpoint or not channel.enabled
                or channel.seen_from == "owner"):
            continue
        try:
            caps = await engine.check(check_request, channel)
        except AdapterFailure:
            engine._capabilities.pop((channel.id, endpoint), None)
            tried_adapters.add(adapter_key)
            continue
        try:
            if _skip_dry_run(engine, key, request, effective_route):
                return True
            _, _, channel = channel_for(ctx, effective_route)
            if (channel is None or channel.endpoint != endpoint or not channel.enabled
                    or channel.seen_from == "owner"):
                continue
            if saved is not None:
                wire = saved["wire"]
                use_prefix = bool(saved.get("delayed"))
                prefix_skipped = bool(saved.get("prefix_skipped"))
                if effective_speak_policy(ctx.store.places.get(effective_route)) == "silent":
                    continue
            else:
                use_prefix = delayed and not is_verbatim(request)
                prefix_skipped = False
                candidate = build_redeliver_request(request, base_request.id, delayed=True) if use_prefix else base_request
                body = prepare(ctx, candidate, effective_route, caps, replay=False)
                if (use_prefix
                        and sum(len(part.text or "") for part in body.content) > caps.max_text_len):
                    body = prepare(ctx, base_request, effective_route, caps, replay=False)
                    use_prefix, prefix_skipped = False, True
                wire = body.model_dump(mode="json", exclude={"topic"} if body.topic is None else set())
            # Persist before POST so an interrupted recovery still queries this adapter and route.
            tried_adapters.add(adapter_key)
            frozen_posts[adapter_key] = {
                "route": effective_route,
                "wire": wire,
                "delayed": use_prefix,
                "prefix_skipped": prefix_skipped,
            }
            state.update(
                ambiguous=True,
                last_route=effective_route,
                last_endpoint=endpoint,
                last_topic=wire.get("topic"),
                last_prefix_skipped=prefix_skipped,
            )
            state.pop("delay_prefix_skipped", None)
            _save_state(ctx, key, state)
            result = await call(ctx, channel, "POST", "/v1/send", AdapterSent, wire)
        except AdapterFailure as exc:
            if channel is not None:
                engine._capabilities.pop((channel.id, channel.endpoint), None)
            if exc.ambiguous:
                return False
            if state["ambiguous"]:
                _clear_ambiguity(ctx, key, state)
            continue
        _confirm(ctx, key, request, state, effective_route, result.channel_message_id, "降级通知已通过外网补发")
        return True
    return False


async def reconcile_degraded(engine, *, respect_backoff: bool = True):
    ctx = engine.ctx
    store = ctx.store
    rows = store.db.execute("SELECT key, value FROM meta WHERE key GLOB 'degraded_notify:*' ORDER BY key").fetchall()
    if not rows:
        return
    for key, raw_value in rows:
        snd_id = json.loads(raw_value)["snd_id"]
        lock = engine.locks.setdefault(snd_id, asyncio.Lock())
        if lock.locked():
            continue
        async with lock:
            row = store.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            if row is None:
                continue
            state = json.loads(row[0])
            now = ctx.now()
            if respect_backoff and datetime.fromisoformat(state["next_at"]) > now:
                continue
            request = store.sends.get(snd_id)
            age_s = (now - datetime.fromisoformat(state["created_at"])).total_seconds()
            if request is None or age_s >= DEGRADED_REDELIVERY_MAX_AGE_S:
                with store.transaction():
                    store.db.execute("DELETE FROM meta WHERE key=?", (key,))
                    ctx.log(request.trace_id if request else "system", "A4", "send",
                            "降级通知超过 24 小时外网未恢复，已停止补发", outcome="skipped",
                            refs={"snd_id": snd_id})
                continue

            if state["ambiguous"] and state["last_route"]:
                try:
                    receipt = await _query_redelivery(engine, state)
                except AdapterFailure as exc:
                    with store.transaction():
                        store.db.execute("DELETE FROM meta WHERE key=?", (key,))
                        ctx.log(request.trace_id, "A4", "send", "降级通知外网补发已停止",
                                outcome="failed", refs={"snd_id": snd_id},
                                detail={"phase": "redelivery", "error_code": exc.error.code})
                    continue
                if receipt and receipt.state == "sent" and receipt.channel_message_id:
                    _confirm(ctx, key, request, state, state["last_route"], receipt.channel_message_id,
                             "降级通知外网补发已确认送达")
                    continue
                if receipt is None or receipt.state != "not_seen":
                    _defer(ctx, key, state, now)
                    continue
                _clear_ambiguity(ctx, key, state)

            if not state.get("frozen_posts") and not state.get("frozen_wires") and not state["ambiguous"]:
                state["redeliver_id"] = _redeliver_id(request)
            try:
                routes = [route for route in destinations(ctx, request) if route != "console:owner"]
            except AgentError:
                routes = []
            if not await _try_routes(engine, key, request, state, routes,
                                     delayed=age_s >= DEGRADED_DELAY_PREFIX_AFTER_S):
                _defer(ctx, key, state, now)
