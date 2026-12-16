"""Compute wake and departure times and publish the non-private bridge payloads."""

import asyncio
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
import hashlib
import json
import logging
import math
import re
from zoneinfo import ZoneInfo

import httpx

from hypo_agent.proactive.works_client import ReadError
from hypo_agent.proactive.works_client.config import Settings
from hypo_agent.proactive.works_client.works import AgendaOverviewArgs, Works
from hypo_agent.config.models import DEFAULT_SMARTHOME_ENDPOINT

SHANGHAI = ZoneInfo("Asia/Shanghai")
SOURCE = "smart_wake"
BRIDGE_TIMEOUT = 2.0
WAKE_TEXT = "起床啦，今天没有定时安排。"
_LOG = logging.getLogger(__name__)
_ACTIVITIES = (
    (("ping-pong", "ping pong", "table tennis", "乒乓球"), 45, 60, "打乒乓球"),
    (("pilates", "普拉提"), 35, 50, "上普拉提课"),
    (("bank", "去银行", "银行办"), 50, 50, "去银行"),
    (("off-campus", "off campus", "外出", "校外"), 50, 50, "外出"),
)
_DEFAULT_ACTIVITY = ((), 30, 50, "有日程")
_TASK_WAKE_NOTE = re.compile(r"^起床提前\s*([0-9]{1,2})\s*分钟[。.]?$", re.MULTILINE)


@dataclass(frozen=True)
class TimedEvent:
    id: str
    start: datetime
    title: str
    end: str = ""

    @property
    def remind_at(self):
        return self.start - timedelta(minutes=estimate_lead_minutes(self))


@dataclass(frozen=True)
class WakePlan:
    day: date
    wake_at: datetime
    preview: str
    wake_text: str = WAKE_TEXT

    @property
    def wake_summary(self):
        return _spoken_time(self.wake_at)

    def alarm(self):
        return {"id": f"smart_wake:{self.day.isoformat()}", "source": SOURCE,
                "fire_at": self.wake_at.isoformat(), "text": self.wake_text, "reason": "按日程和作息设定",
                "volume": 0.65,
                "max_rings": 3, "snooze_minutes": 5}


def _local(value: datetime) -> datetime:
    return value.astimezone(SHANGHAI) if value.tzinfo else value.replace(tzinfo=SHANGHAI)


def _activity(event: TimedEvent):
    title = event.title.casefold()
    return next((item for item in _ACTIVITIES if any(word in title for word in item[0])),
                _DEFAULT_ACTIVITY)


def estimate_lead_minutes(event: TimedEvent, *, waking: bool = False) -> int:
    _, departure, wake, _ = _activity(event)
    return wake if waking else departure


def _number(value: int) -> str:
    digits = "零一二三四五六七八九"
    tens, ones = divmod(value, 10)
    return ((digits[tens] if tens > 1 else "") + "十" + (digits[ones] if ones else "")
            if tens else digits[ones])


def _spoken_time(at: datetime) -> str:
    period = next(label for before, label in ((6, "凌晨"), (12, "早上"), (13, "中午"), (18, "下午"), (24, "晚上"))
                  if at.hour < before)
    hour = at.hour % 12 or 12
    spoken_hour = "两" if hour == 2 else _number(hour)
    minute = ""
    if at.minute:
        minute = ("零" if at.minute < 10 else "") + _number(at.minute) + "分"
    return f"{period}{spoken_hour}点{minute}"


def compute_wake_plan(
    sleep_start: datetime | None,
    events: list[TimedEvent],
    now: datetime,
    *,
    wake_day: date | None = None,
    deferred_task_minutes: int | None = None,
) -> WakePlan:
    now = _local(now)
    sleep_start = _local(sleep_start) if sleep_start is not None else None
    if wake_day is None:
        in_morning = now.time() < time(12, 30)
        continuing_sleep = sleep_start is not None and now - timedelta(hours=24) <= sleep_start <= now
        if continuing_sleep:
            wake_day = max(now.date(), (sleep_start + timedelta(hours=9)).date())
        else:
            wake_day = now.date() if in_morning else now.date() + timedelta(days=1)
    day_start = datetime.combine(wake_day, time(), SHANGHAI)
    if (sleep_start is None or sleep_start > now
            or (sleep_start + timedelta(hours=9)).date() != wake_day):
        sleep_start = day_start.replace(hour=1, minute=30)

    full = sleep_start + timedelta(hours=9)
    candidates = [max(full, day_start.replace(hour=12, minute=30))]
    timed = sorted(((_local(event.start), event) for event in events if _local(event.start).date() == wake_day),
                   key=lambda item: (item[0], item[1].id))
    # An early commitment can override a full night's sleep. Use the first event's lead time.
    if timed and timed[0][0].hour < 15:
        start, first = timed[0]
        candidates.append(start - timedelta(minutes=estimate_lead_minutes(first, waking=True)))
    if deferred_task_minutes is not None and deferred_task_minutes > 0:
        task_at = max(day_start.replace(hour=6), full - timedelta(minutes=min(deferred_task_minutes, 60)))
        if task_at < full:
            candidates.append(task_at)
    wake_at = min(candidates)

    text, _ = _build_preview_text(wake_day, now, timed, wake_at)
    return WakePlan(wake_day, wake_at, text, wake_text(timed, wake_at))


def wake_text(timed: list[tuple[datetime, TimedEvent]], wake_at: datetime) -> str:
    """The alarm's spoken line: the first timed item still ahead on the wake day, with its time."""
    upcoming = [(start, event) for start, event in timed if start >= wake_at]
    if not upcoming:
        return WAKE_TEXT
    start, first = upcoming[0]
    rest = f"，之后还有 {len(upcoming) - 1} 项" if len(upcoming) > 1 else ""
    return f"起床啦，今天第一项是{_spoken_time(start)}的{first.title}{rest}。"


def _build_preview_text(
    wake_day: date,
    now: datetime,
    timed: list[tuple[datetime, TimedEvent]],
    wake_at: datetime | None,
) -> tuple[str, str | None]:
    entries = []
    for start, event in timed[:3]:
        label = _activity(event)[3]
        entries.append(_spoken_time(start) + (label if label == "有日程" else "要" + label))
    schedule = "，".join(entries) or "没有定时安排"
    if len(timed) > 3:
        schedule += "，其余安排请看日清单"
    day_label = "今天" if wake_day == now.date() else "明天"
    if wake_at is None:
        return f"晚安。{day_label}{schedule}。", None
    summary = _spoken_time(wake_at)
    return f"晚安。{day_label}{schedule}，我会在{summary}叫你起床。", summary


def _effective_wake_time(
    wake_day: date,
    existing: dict[str, dict],
    saved: list[dict],
) -> datetime | None:
    alarm_id = f"smart_wake:{wake_day.isoformat()}"
    saved_map = {item["id"]: item for item in saved if isinstance(item.get("id"), str)}
    if alarm_id in saved_map:
        primary = saved_map[alarm_id]
        if primary.get("status", "scheduled") in ("scheduled", "ringing") and isinstance(primary.get("fire_at"), str):
            try:
                return _local(datetime.fromisoformat(primary["fire_at"]))
            except ValueError:
                pass
    existing_primary = existing.get(alarm_id)
    if (existing_primary is not None
            and existing_primary.get("source") in ("manual", "schedule")
            and existing_primary.get("status") in ("scheduled", "ringing")
            and isinstance(existing_primary.get("fire_at"), str)):
        try:
            return _local(datetime.fromisoformat(existing_primary["fire_at"]))
        except ValueError:
            pass
    # Fall back to any active wake-style manual/schedule alarm on that day if smart_wake:<day> was cancelled/replaced.
    candidates: list[datetime] = []
    for item in existing.values():
        if item.get("source") == SOURCE or item.get("status") not in ("scheduled", "ringing"):
            continue
        if not (item.get("skip_if_awake") or "wake" in str(item.get("id", "")).lower()):
            continue
        raw_fire = item.get("fire_at")
        if not isinstance(raw_fire, str):
            continue
        try:
            fire_local = _local(datetime.fromisoformat(raw_fire))
        except ValueError:
            continue
        if fire_local.date() == wake_day:
            candidates.append(fire_local)
    return min(candidates) if candidates else None


def timed_events(agenda: dict) -> list[TimedEvent]:
    events = []
    for event in agenda["events"]:
        if event.get("status", "pending") != "pending" or not event.get("time"):
            continue
        try:
            start = datetime.fromisoformat(f"{event['date']}T{event['time']}")
        except ValueError:
            continue
        events.append(TimedEvent(event["id"], _local(start), event.get("title") or "未命名日程",
                                 event.get("end") or ""))
    return sorted(events, key=lambda event: event.start)


async def load_works_agenda(start: date, end: date) -> dict:
    return await asyncio.to_thread(Works(Settings()).agenda_overview, AgendaOverviewArgs(
        date_from=start.isoformat(), date_to=end.isoformat(), include_done=False,
        include_overdue_days=0, limit=120,
    ))


def bridge_endpoint(ctx) -> str:
    cfg = ctx.config.current.notify.voice_bypass
    return (cfg.endpoint if cfg else DEFAULT_SMARTHOME_ENDPOINT).rstrip("/")


def bridge_client():
    return httpx.AsyncClient(trust_env=False, timeout=BRIDGE_TIMEOUT)


async def bridge_get(client, path, **kwargs):
    return (await client.get(path, **kwargs)).raise_for_status().json()


def _latest_sleep_start(db, now):
    row = db.execute("""SELECT json_extract(data,'$.occurred_at') FROM events
        WHERE json_extract(data,'$.channel_id') = 'ops' AND json_extract(data,'$.place.id') = 'home'
        AND (json_extract(data,'$.dedup_key') = 'ops:home:sleep_start'
             OR json_extract(data,'$.dedup_key') GLOB 'ops:home:sleep_start:*')
        AND julianday(json_extract(data,'$.occurred_at')) BETWEEN julianday(?) AND julianday(?)
        ORDER BY julianday(json_extract(data,'$.occurred_at')) DESC, rowid DESC LIMIT 1""",
        ((now - timedelta(hours=24)).isoformat(), now.isoformat())).fetchone()
    return _local(datetime.fromisoformat(row[0])) if row else None


def _task_overrides(agenda):
    overrides = {}
    for task in agenda.get("tasks", []):
        if task.get("status") != "pending":
            continue
        for minutes in _TASK_WAKE_NOTE.findall(task.get("notes") or ""):
            day = task["date"]
            overrides[day] = max(overrides.get(day, 0), int(minutes))
    return overrides


async def _remind_departures(ctx, client, endpoint, now, events, presence, speaker_entity):
    if not (presence.get("ha_ready") is True and presence.get("at_home") is True
            and presence.get("sleeping") is False):
        return
    for event in events:
        if event.start.date() != now.date() or not event.remind_at <= now < event.start:
            continue
        # Retain the same request ID through a lost bridge response and across core restarts.
        fingerprint = hashlib.sha256(f"{event.start.date()}:{event.id}".encode()).hexdigest()[:26]
        key = f"home:departure:{fingerprint}"
        db = ctx.store.db
        row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if row and row[0] == "sent":
            continue
        stored = json.loads(row[0]) if row else {}
        attempt = stored.get("attempt", 0)
        payload = stored.get("payload", stored if "request_id" in stored else None)
        if payload is None:
            label = _activity(event)[3]
            destination = "出门" if label == "有日程" else label
            minutes = math.ceil((event.start - now).total_seconds() / 60)
            text = f"提醒一下，再过{_number(minutes)}分钟该{destination}了。"
            request_id = f"snd_departure_{fingerprint}" + (f"_{attempt}" if attempt else "")
            payload = {"request_id": request_id, "text": text,
                       "mode": "normal", "bypass_sleep": False}
            if speaker_entity is not None:
                payload["speaker_entity"] = speaker_entity
            db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)",
                       (key, json.dumps({"attempt": attempt, "payload": payload}, ensure_ascii=False)))
        response = await client.post(f"{endpoint}/voice/announce", json=payload)
        spoken = response.raise_for_status().json().get("spoken")
        if spoken is True:
            db.execute("UPDATE meta SET value='sent' WHERE key=?", (key,))
        elif spoken is False:
            db.execute("UPDATE meta SET value=? WHERE key=?", (json.dumps({"attempt": attempt + 1}), key))


class SmartWake:
    def __init__(self, ctx):
        self.ctx = ctx
        self.last_sync_at: datetime | None = None
        self.sync_failed_at: datetime | None = None
        self.events: list[TimedEvent] = []
        self.task_overrides: dict[str, int] = {}

    async def run(self, now: datetime):
        ctx = self.ctx
        now = _local(now)
        cfg = ctx.config.current.notify.voice_bypass
        if not cfg or not cfg.enabled or ctx.config.current.gate.dry_run:
            return
        refresh = (self.last_sync_at is None or self.last_sync_at.date() != now.date()
                   or abs(now - self.last_sync_at) >= timedelta(minutes=10))
        if self.sync_failed_at is not None and timedelta(0) <= now - self.sync_failed_at < timedelta(seconds=60):
            refresh = False
        endpoint = bridge_endpoint(ctx)
        tomorrow = now.date() + timedelta(days=1)
        if refresh:
            try:
                agenda = await load_works_agenda(now.date(), tomorrow)
                self.events = timed_events(agenda)
                self.task_overrides = _task_overrides(agenda)
            except ReadError as exc:
                self._sync_failed(now, exc)
                refresh = False
        if not refresh and not any(event.start.date() == now.date() and event.remind_at <= now < event.start
                                   for event in self.events):
            return
        async with bridge_client() as client:
            try:
                presence = await bridge_get(client, f"{endpoint}/presence")
                if not isinstance(presence, dict):
                    raise ValueError("invalid bridge presence")
            except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
                if refresh:
                    self._sync_failed(now, exc)
                return
            if refresh:
                try:
                    await self._sync(client, endpoint, now, tomorrow, presence)
                except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
                    self._sync_failed(now, exc)
                else:
                    self.last_sync_at = now
                    self.sync_failed_at = None
            try:
                await _remind_departures(ctx, client, endpoint, now, self.events, presence, cfg.speaker_entity)
            except (httpx.HTTPError, ValueError, AttributeError):
                return

    def _sync_failed(self, now, exc):
        self.sync_failed_at = now
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
        _LOG.warning("SmartWake sync failed (%s). Will retry on a Duty tick.", status)

    async def _sync(self, client, endpoint, now, tomorrow, presence):
        db = self.ctx.store.db
        sleep_start = _latest_sleep_start(db, now) if presence.get("sleeping") is not False else None
        next_day = compute_wake_plan(sleep_start, self.events, now, wake_day=tomorrow,
                                     deferred_task_minutes=self.task_overrides.get(tomorrow.isoformat()))
        day = now.date()
        today = compute_wake_plan(sleep_start, self.events, now, wake_day=day,
                                  deferred_task_minutes=self.task_overrides.get(day.isoformat()))
        first_future = next((event for event in self.events if event.start.date() == day and event.start > now), None)
        catch_up = (today.wake_at <= now and first_future is not None and first_future.start.hour < 15
                    and first_future.start - timedelta(minutes=estimate_lead_minutes(first_future, waking=True)) <= now
                    and presence.get("sleeping") is not False)
        if catch_up:
            wake_at = now + timedelta(seconds=60)
            today = replace(today, wake_at=wake_at, preview=today.preview.replace(
                today.wake_summary, _spoken_time(wake_at)))
        # The bridge accepts upserts only for future, scheduled alarms.
        history = await bridge_get(client, f"{endpoint}/alarms")
        items = history.get("items") if isinstance(history, dict) else None
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise ValueError("invalid bridge alarm history")
        existing = {item["id"]: item for item in items if isinstance(item.get("id"), str)}
        alarms = []
        for plan in (today, next_day):
            if plan.wake_at <= now:
                continue
            alarm = plan.alarm()
            previous = existing.get(alarm["id"])
            if previous:
                if previous.get("source") in ("manual", "schedule"):
                    continue
                prev_status = previous.get("status")
                sync_cancelled = prev_status == "cancelled" and previous.get("cancelled_by") == "sync"
                if not sync_cancelled and (prev_status != "scheduled"
                                           or datetime.fromisoformat(str(previous.get("fire_at"))) <= now):
                    continue
            alarms.append(alarm)
        # The bridge considers lights-off before 04:00 part of the preceding evening.
        preview = today if now.hour < 4 else next_day
        response = await client.post(f"{endpoint}/alarms/sync", json={"alarms": alarms, "source": SOURCE})
        data = response.raise_for_status().json()
        saved = data.get("alarms") if isinstance(data, dict) else None
        if not isinstance(saved, list) or any(not isinstance(item, dict) for item in saved):
            raise ValueError("invalid bridge sync response")
        confirmed = {item.get("id"): item.get("fire_at") for item in saved if isinstance(item.get("id"), str)}
        for alarm in alarms:
            fire_at = confirmed.get(alarm["id"])
            if (not isinstance(fire_at, str) or datetime.fromisoformat(fire_at)
                    != datetime.fromisoformat(alarm["fire_at"])):
                raise ValueError("bridge did not confirm the requested alarm")
        preview_timed = sorted(
            ((_local(event.start), event) for event in self.events if _local(event.start).date() == preview.day),
            key=lambda item: (item[0], item[1].id),
        )
        effective_wake = _effective_wake_time(preview.day, existing, saved)
        preview_text, wake_summary = _build_preview_text(preview.day, now, preview_timed, effective_wake)
        response = await client.post(f"{endpoint}/preview/set", json={
            "date": preview.day.isoformat(), "text": preview_text, "wake_summary": wake_summary})
        if response.raise_for_status().status_code != 200:
            raise ValueError("bridge preview did not return 200")
