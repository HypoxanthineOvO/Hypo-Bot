"""Warm send capabilities and store only the matched time windows, not the full calendar."""
import asyncio
from datetime import datetime, time, timedelta

from hypo_agent.proactive.smarthome_wake import SHANGHAI, load_works_agenda, timed_events
from hypo_agent.shared.owner_state import AGENDA_KEY
from hypo_agent.shared.paired_places import stand_in_pairs


def _windows(agenda, cfg):
    windows = []
    for event in timed_events(agenda):
        title = event.title.casefold()
        if any(k.strip() and k.strip().casefold() in title for k in cfg.schedule_exclude_keywords):
            continue
        for mode, keywords, duration in (
            ("hard_unavailable", cfg.hard_unavailable_keywords, cfg.flight_default_duration_minutes),
            ("soft_busy", cfg.soft_busy_keywords, cfg.meeting_default_duration_minutes),
        ):
            match = next((k.strip() for k in keywords if k.strip() and k.strip().casefold() in title), None)
            if not match:
                continue
            try:
                end = datetime.combine(event.start.date(), time.fromisoformat(event.end), event.start.tzinfo)
                if end < event.start:
                    end += timedelta(days=1)
            except ValueError:
                end = event.start + timedelta(minutes=duration)
            windows.append(dict(state=mode, start=event.start.isoformat(), until=end.isoformat(), reason=match))
            break
    return sorted(windows, key=lambda row: row["state"] != "hard_unavailable")


async def refresh_agenda(ctx, now):
    cfg = ctx.config.current.routing.stand_in
    if not cfg.enabled:
        return
    try:
        previous = ctx.gate.meta_get(AGENDA_KEY)
        if previous and 0 <= (now - datetime.fromisoformat(previous["at"])).total_seconds() < cfg.schedule_cache_ttl_s:
            return
    except (ValueError, KeyError, TypeError):
        pass
    day = now.astimezone(SHANGHAI).date()
    try:
        # Include overnight flights. A failed fetch also gets a TTL to avoid tight retries.
        agenda = await load_works_agenda(day - timedelta(days=1), day)
        windows = _windows(agenda, cfg)
    except Exception:
        windows = []
    ctx.gate.meta_put(AGENDA_KEY, {"at": now.isoformat(), "windows": windows})


async def _warm_channel(ctx, channel):
    try:
        await ctx.outbound.adapter_capabilities(channel)
    except Exception:
        # With no live cache entry the pair is ineligible.
        pass


async def refresh_availability(ctx, now):
    if not ctx.config.current.routing.stand_in.enabled:
        return
    targets = {ch.id: ch for ch in stand_in_pairs(ctx).values() if ch.kind == "real"}
    await asyncio.gather(refresh_agenda(ctx, now), *(
        _warm_channel(ctx, ch) for ch in targets.values()))
