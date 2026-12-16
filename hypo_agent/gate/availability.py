"""Local-only snapshot. Duty refreshes the timed agenda outside dispatch."""
from datetime import datetime, timedelta

from hypo_agent.shared.meta import load
from hypo_agent.shared.owner_state import AGENDA_KEY, active_delegation, current_owner_state
from .night_mode import evaluate_night_autonomous
from .notify import owner_is_sleeping


def _scheduled(ctx, cfg, now):
    try:
        cache = load(ctx, AGENDA_KEY)
        if not cache or not 0 <= (now - datetime.fromisoformat(cache["at"])).total_seconds() < cfg.schedule_cache_ttl_s:
            return None
        for window in cache["windows"]:
            if datetime.fromisoformat(window["start"]) <= now < datetime.fromisoformat(window["until"]):
                return window
    except (ValueError, TypeError, KeyError):
        pass
    return None


def owner_availability(ctx, now=None):
    now = now or ctx.now()
    cfg = ctx.config.current.routing.stand_in
    default = dict(state="available", reason="", source="default", until=None, delegation=None)
    if not cfg.enabled:
        return default
    if delegation := active_delegation(ctx, now):
        return dict(state=delegation["mode"], reason=delegation["reason"], source="delegation",
                    until=delegation["until"], delegation=delegation)
    night = evaluate_night_autonomous(ctx, now)
    if night["owner_sleeping"] or (not night["enabled"] and owner_is_sleeping(ctx, now)):
        return {**default, "state": "hard_unavailable", "reason": "已入睡", "source": "sleep"}
    window = _scheduled(ctx, cfg, now)
    if window:
        return {**default, "state": window["state"], "reason": window["reason"],
                "source": "schedule", "until": window["until"]}
    if night["reason"] == "night_window":
        return {**default, "state": "soft_busy", "reason": "夜间，尚未确认入睡", "source": "sleep"}
    state = current_owner_state(ctx, now)
    if state and state["mode"] in cfg.busy_owner_modes:
        return {**default, "state": "soft_busy", "source": "owner_state", "reason": state["mode"],
                "until": (datetime.fromisoformat(state["updated_at"]) + timedelta(hours=4)).isoformat()}
    return default
