"""Send the morning agenda and timed reminders from the live Works plan."""

import argparse
from datetime import datetime, timedelta
import logging
import os
import re

import httpx

from . import OpsNotifier, cards
from ._runner import TZ, notification, send, version_key

log = logging.getLogger(__name__)
WORKS_URL = (os.environ.get("HYPO_WORKS_URL") or "http://127.0.0.1:4173").rstrip("/") + "/api/state"
CLOCK = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")


def read_plan():
    try:
        with httpx.Client(timeout=5, trust_env=False) as client:
            response = client.get(WORKS_URL)
            response.raise_for_status()
            plan = response.json()["data"]
        if not isinstance(plan, dict):
            raise ValueError
        return plan
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        log.warning("Hypo-Works 暂时无法读取，本轮跳过")
        return None


def pending_today(rows, day):
    return [item for item in rows if item.get("date") == day and
            not any(item.get(flag) for flag in ("abandoned", "skip", "done", "resolved"))]


def item_facts(item):
    return {field: item.get(field) for field in ("id", "date", "time", "timeText", "title", "location")}


def daily_card(events, tasks, deadlines, at):
    lines = [
        " · ".join(filter(None, (label, item.get("time"), item.get("title"), item.get("location"))))
        for label, items in (("活动", events), ("待办", tasks)) for item in items
    ]
    lines.extend(" · ".join(filter(None, ("截止", item["date"], item.get("timeText"), item.get("title"))))
                 for item in deadlines)
    return cards.render_card(f"今日日程 · {at:%m-%d}", lines or ["今天没有待办、活动或临近截止事项。"],
                             source="Hypo-Works", at=at)


def run_tick(*, now=None, dry_run=False, force_daily=False, notifier=None, fetch=None):
    now = now.astimezone(TZ) if now is not None else datetime.now(TZ)
    plan = (fetch or read_plan)()
    if plan is None:
        return False
    notifier = notifier or OpsNotifier()
    day = now.date().isoformat()
    events = sorted(pending_today(plan.get("events", []), day), key=lambda item: item.get("time") or "99:99")
    tasks = pending_today(plan.get("tasks", []), day)
    success = True
    # The Telegram adapter owns the scheduled interactive morning agenda.
    if force_daily:
        deadlines = [item for item in plan.get("deadlines", []) if item.get("showFrom") and item.get("date")
                     and item["showFrom"] <= day <= item["date"]
                     and not any(item.get(flag) for flag in ("resolved", "done", "abandoned"))]
        deadlines.sort(key=lambda item: item["date"])
        card = daily_card(events, tasks, deadlines, now)
        facts = [[item_facts(item) for item in group] for group in (events, tasks, deadlines)]
        key = version_key(f"agenda:daily:{day}", facts)
        success = send(notifier, notification(card, "agenda-watch", "notice", "schedule", key), dry_run=dry_run)

    for kind, items in (("task", tasks), ("event", events)):
        for item in items:
            clock = item.get("time") or ""
            if not CLOCK.fullmatch(clock) or not item.get("id"):
                continue
            start = datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=TZ)
            elapsed = now - (start - timedelta(minutes=30))
            if timedelta(0) <= elapsed <= timedelta(seconds=120):
                key = version_key(f"agenda:reminder:{kind}:{item['id']}:{day}T{clock}", item_facts(item))
                card = cards.render_agenda_reminder(item.get("title"), clock, location=item.get("location"), at=now)
                if not send(notifier, notification(card, "agenda-watch", "notice", "schedule", key), dry_run=dry_run):
                    success = False
    return success


def main():
    parser = argparse.ArgumentParser(description="推送 Hypo-Works 今日日程和开始前提醒")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force-daily", action="store_true")
    args = parser.parse_args()
    return int(not run_tick(dry_run=args.dry_run, force_daily=args.force_daily))


if __name__ == "__main__":
    raise SystemExit(main())
