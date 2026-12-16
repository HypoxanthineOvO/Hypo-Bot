"""Persistent one-shot delivery queue. Core submits messages through Gate."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import sqlite3
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from hypo_agent.gate.notify import home_transitions, owner_activity_after
from hypo_agent.gate.secrets import redact_secrets
from hypo_agent.schema import OwnerTarget, PlaceTarget, SendContent, SendRequest

PREFIX = "deferred_delivery:"
_ACTIVE_CLAIMS: set[tuple[sqlite3.Connection, str]] = set()
_AWAITING_GATE = {"received", "approved", "sending", "deferred", "waiting_ask", "unknown"}
_DeliveryId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class DeferredDelivery(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    id: _DeliveryId
    target: OwnerTarget | PlaceTarget
    text: str = Field(min_length=1)
    scheduled_at: AwareDatetime
    trigger: Literal["deliver_at", "on_wake"]
    deliver_at: AwareDatetime | None = None
    not_before: AwareDatetime | None = None
    fallback_at: AwareDatetime | None = None
    status: Literal["pending", "dispatching", "sent", "failed", "cancelled"] = "pending"
    gate_status: str | None = None
    error: str | None = None

    @model_validator(mode="after")
    def validate_trigger(self):
        if self.trigger == "deliver_at":
            if self.deliver_at is None or self.not_before is not None or self.fallback_at is not None:
                raise ValueError("timed delivery requires deliver_at and no wake times")
        elif self.deliver_at is not None:
            raise ValueError("on_wake cannot be combined with deliver_at")
        elif self.not_before is not None and self.fallback_at is not None and self.fallback_at < self.not_before:
            raise ValueError("fallback_at must be at or after not_before")
        if isinstance(self.target, PlaceTarget):
            channel, _, place = self.target.place.partition(":")
            if not channel or not place:
                raise ValueError("place must be a channel:place key")
        return self

    @property
    def request_id(self):
        return "snd_deferred_" + sha256(self.id.encode()).hexdigest()[:32]


def schedule_deferred_delivery(
    db: sqlite3.Connection, delivery_id: str, *, target: OwnerTarget | PlaceTarget, text: str,
    deliver_at: datetime | str | None = None, on_wake: bool = False, not_before: datetime | str | None = None,
    fallback_at: datetime | str | None = None, now: datetime | None = None,
) -> DeferredDelivery:
    """Schedule on an initialized core.db connection. Wake mode defaults not_before to the schedule time."""
    trigger = "on_wake" if on_wake or not_before is not None or fallback_at is not None else "deliver_at"
    item = DeferredDelivery(id=delivery_id, target=target, text=redact_secrets(text).strip(),
                            scheduled_at=now or datetime.now(timezone.utc), trigger=trigger, deliver_at=deliver_at,
                            not_before=not_before, fallback_at=fallback_at)
    key = PREFIX + item.id
    db.execute("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO NOTHING",
               (key, item.model_dump_json()))
    (raw,) = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    stored = DeferredDelivery.model_validate_json(raw)
    intent = {"target", "text", "trigger", "deliver_at", "not_before", "fallback_at"}
    if stored.model_dump(include=intent) != item.model_dump(include=intent):
        raise ValueError("deferred delivery ID is already in use")
    return stored


def list_deferred_deliveries(db: sqlite3.Connection) -> list[DeferredDelivery]:
    rows = db.execute("SELECT value FROM meta WHERE key GLOB ? ORDER BY key", (PREFIX + "*",))
    return [DeferredDelivery.model_validate_json(raw) for (raw,) in rows]


def cancel_deferred_delivery(db: sqlite3.Connection, delivery_id: str) -> bool:
    return db.execute("""UPDATE meta SET value = json_set(value, '$.status', 'cancelled')
        WHERE key=? AND json_extract(value, '$.status')='pending'""",
        (PREFIX + delivery_id,)).rowcount == 1


def _due(ctx, item, now):
    if item.deliver_at is not None:
        return now >= item.deliver_at
    if item.fallback_at is not None and now >= item.fallback_at:
        return True
    since = max(item.scheduled_at, item.not_before or item.scheduled_at)
    return now >= since and (
        any(transition == "home:wake_up" for transition, _ in home_transitions(ctx, since, now))
        or next(owner_activity_after(ctx, since, now), None) is not None
    )


def _finish(ctx, item, result, *, error=None):
    if result is None and item.gate_status in _AWAITING_GATE:
        return None
    gate_status = result.status if result else None
    awaiting = gate_status in _AWAITING_GATE
    if awaiting and item.gate_status == gate_status:
        return None
    item.gate_status = gate_status
    if awaiting:
        item.status = "dispatching"
    else:
        item.status = "sent" if gate_status in {"sent", "dry_run"} else "failed"
    item.error = (error or gate_status or "interrupted_before_gate") if item.status == "failed" else None
    ctx.store.db.execute("""UPDATE meta SET value=?
        WHERE key=? AND json_extract(value,'$.status')='dispatching'""",
        (item.model_dump_json(), PREFIX + item.id))
    return None if awaiting else item


async def flush_deferred_deliveries(ctx, now: datetime) -> list[DeferredDelivery]:
    """Claim durably before Gate submission and recover results by stable request ID."""
    db = ctx.store.db
    rows = db.execute("""SELECT value FROM meta WHERE key GLOB ?
        AND json_extract(value,'$.status') IN ('pending', 'dispatching') ORDER BY key""",
        (PREFIX + "*",)).fetchall()
    finished = []
    for (raw,) in rows:
        item = DeferredDelivery.model_validate_json(raw)
        claim = (db, item.id)
        if item.status == "dispatching":
            if claim in _ACTIVE_CLAIMS:
                continue
            result = _finish(ctx, item, ctx.store.sends.get(item.request_id))
        elif _due(ctx, item, now):
            # A crash after this transition may lose delivery, but never resubmits an uncertain send.
            with ctx.store.transaction():
                claimed = db.execute("""UPDATE meta SET value=json_set(value,'$.status','dispatching')
                    WHERE key=? AND json_extract(value,'$.status')='pending'""",
                    (PREFIX + item.id,)).rowcount
            if not claimed:
                continue
            _ACTIVE_CLAIMS.add(claim)
            try:
                request = SendRequest(id=item.request_id, trace_id="system", from_node="core",
                    kind="notify_owner" if isinstance(item.target, OwnerTarget) else "say", target=item.target,
                    content=[SendContent(type="text", text=item.text)],
                    content_hash=sha256(item.text.encode()).hexdigest())
                sent = await ctx.gate.submit(request)
            except Exception as exc:
                result = _finish(ctx, item, ctx.store.sends.get(item.request_id), error=type(exc).__name__)
            else:
                result = _finish(ctx, item, sent)
            finally:
                _ACTIVE_CLAIMS.discard(claim)
        else:
            continue
        if result is not None:
            finished.append(result)
    return finished


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="path to an initialized core.db")
    actions = parser.add_subparsers(dest="action", required=True)
    schedule = actions.add_parser("schedule")
    schedule.add_argument("id")
    schedule.add_argument("--text", required=True)
    targets = schedule.add_mutually_exclusive_group(required=True)
    targets.add_argument("--owner-tier", choices=("info", "important", "nightly"))
    targets.add_argument("--place", help="channel:place key")
    schedule.add_argument("--topic")
    triggers = schedule.add_mutually_exclusive_group(required=True)
    triggers.add_argument("--deliver-at", help="ISO timestamp with timezone")
    triggers.add_argument("--on-wake", action="store_true")
    schedule.add_argument("--not-before", help="earliest wake activity, ISO timestamp with timezone")
    schedule.add_argument("--fallback-at", help="wake fallback, ISO timestamp with timezone")
    actions.add_parser("list")
    actions.add_parser("cancel").add_argument("id")
    args = parser.parse_args(argv)
    try:
        uri = args.db.expanduser().resolve().as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as db:
            if args.action == "schedule":
                if args.place and args.topic:
                    parser.error("--topic requires --owner-tier")
                target = (PlaceTarget(place=args.place) if args.place else
                          OwnerTarget(owner_tier=args.owner_tier, topic=args.topic))
                item = schedule_deferred_delivery(db, args.id, target=target, text=args.text,
                    deliver_at=args.deliver_at, on_wake=args.on_wake, not_before=args.not_before,
                    fallback_at=args.fallback_at)
                print(item.model_dump_json())
            elif args.action == "list":
                for item in list_deferred_deliveries(db):
                    print(item.model_dump_json())
            else:
                return 0 if cancel_deferred_delivery(db, args.id) else 1
    except (ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
