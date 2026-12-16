"""Per-requester image usage."""

from hypo_agent.switchboard.state import identify


DAILY_IMAGE_LIMIT = 3


def resolve_requester_key(ctx, delivery):
    visited = set()
    while delivery.id not in visited:
        visited.add(delivery.id)
        origin = ctx.store.deliveries.get(delivery.origin_dlv_id) if delivery.origin_dlv_id else None
        if not origin or origin.id in visited:
            break
        delivery = origin

    if delivery.tags and delivery.tags.from_owner:
        return None
    event = next((event for event in reversed(delivery.events) if event.kind == "message"), None)
    person, owner, _ = identify(ctx, event) if event else (None, False, False)
    if owner:
        return None
    person_id = (
        (person.id if person else None)
        or (delivery.person.person_id if delivery.person else None)
        or (delivery.tags.person.person_id if delivery.tags else None)
    )
    if person_id:
        person = person or ctx.store.persons.get(person_id)
        return None if person and person.is_owner else f"person:{person_id}"
    if event and event.channel_id and event.sender and event.sender.account:
        return f"{event.channel_id}:{event.sender.account}"
    return None


def _usage_key(ctx, requester_key, now):
    now = ctx.now() if now is None else now
    if now.tzinfo is None:
        now = now.replace(tzinfo=ctx.timezone())
    return f"peer_quota:image:{now.astimezone(ctx.timezone()):%Y-%m-%d}:{requester_key}"


def _read_usage(ctx, key):
    row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return int(row[0]) if row else 0


def get_image_usage(ctx, requester_key, now=None) -> tuple[int, int]:
    used = _read_usage(ctx, _usage_key(ctx, requester_key, now)) if requester_key is not None else 0
    return used, DAILY_IMAGE_LIMIT


def consume_image_quota(ctx, requester_key, now=None) -> tuple[bool, int, int]:
    if requester_key is None:
        return True, 0, DAILY_IMAGE_LIMIT
    key = _usage_key(ctx, requester_key, now)
    with ctx.store.transaction():
        used = _read_usage(ctx, key)
        if used >= DAILY_IMAGE_LIMIT:
            return False, used, DAILY_IMAGE_LIMIT
        ctx.store.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, str(used + 1)))
        return True, used + 1, DAILY_IMAGE_LIMIT
