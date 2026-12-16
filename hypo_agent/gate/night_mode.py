"""Evaluate the current night mode for a delivery or a gate decision."""
from datetime import datetime, timedelta, timezone, tzinfo
from sqlite3 import OperationalError

from hypo_agent.config.models import NightAutonomousConfig

__all__ = ["is_in_night_window", "is_night_voice_quiet", "owner_recently_active", "evaluate_night_autonomous"]


def is_in_night_window(cfg: NightAutonomousConfig, now: datetime, tz: tzinfo) -> bool:
    local = now.astimezone(tz)
    minute = local.hour * 60 + local.minute
    start = cfg.start_hour * 60 + cfg.start_minute
    end = cfg.end_hour * 60 + cfg.end_minute
    if start <= end:
        return start <= minute < end
    return minute >= start or minute < end


def _read_event_state(ctx, read) -> bool:
    if getattr(getattr(ctx, "store", None), "db", None) is None:
        return False
    try:
        return read()
    except OperationalError as exc:
        if str(exc) != "no such table: events":
            raise
        return False


def owner_recently_active(ctx, now: datetime, grace_minutes: int) -> bool:
    if grace_minutes <= 0:
        return False

    from .notify import owner_activity_after

    now = now.astimezone(timezone.utc)
    since = now - timedelta(minutes=grace_minutes)
    return _read_event_state(ctx, lambda: next(owner_activity_after(ctx, since, now), None) is not None)


def is_night_voice_quiet(ctx, now: datetime | None = None) -> bool:
    from .notify import owner_is_sleeping

    cfg = ctx.config.current.gate.night_autonomous
    now = ctx.now() if now is None else now
    return ((cfg.enabled and is_in_night_window(cfg, now, ctx.timezone()))
            or _read_event_state(ctx, lambda: owner_is_sleeping(ctx, now)))


def _guidance(cfg: NightAutonomousConfig) -> str:
    action = (
        "已核验熟人或协作者提出明显合理、可逆、主人很可能同意且不触红线的请求（如润色课件、修页面或脚本、补链接），"
        "直接决定并执行，别以没权限为由推脱，也别调用 ask.owner 等主人醒来确认。"
        if cfg.auto_approve_known_reversible else "按常规授权范围处理请求。"
    )
    notice = (
        "音箱和叫醒设备仅限获授权者触发，勿转用微信 notify_owner(important) 催促。"
        "结果记静默 info 或放进晚间汇总，留待次日查看。仅遇删数据、改密码鉴权、花钱、对外泄密等红线或极端故障才即时打扰。"
        if cfg.suppress_non_urgent_owner_interrupts else "音箱和叫醒设备仅限获授权者触发。"
    )
    return "当前处于夜间自主模式，主人可能已睡。" + action + notice


def evaluate_night_autonomous(ctx, now: datetime | None = None) -> dict:
    cfg = ctx.config.current.gate.night_autonomous
    sleeping = in_window = active = False
    reason = "disabled"
    if cfg.enabled:
        from .notify import owner_is_sleeping

        now = ctx.now() if now is None else now
        sleeping = cfg.respect_sleep_state and _read_event_state(ctx, lambda: owner_is_sleeping(ctx, now))
        in_window = is_in_night_window(cfg, now, ctx.timezone())
        if sleeping:
            active, reason = True, "owner_sleeping"
        elif not in_window:
            reason = "daytime"
        elif owner_recently_active(ctx, now, cfg.active_owner_grace_minutes):
            reason = "owner_active"
        else:
            active, reason = True, "night_window"

    return {
        "enabled": cfg.enabled,
        "active": active,
        "reason": reason,
        "owner_sleeping": sleeping,
        "in_night_window": in_window,
        "auto_approve_known_reversible": cfg.auto_approve_known_reversible,
        "suppress_non_urgent_owner_interrupts": cfg.suppress_non_urgent_owner_interrupts,
        "guidance": _guidance(cfg) if active else "",
    }
