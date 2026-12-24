"""Look up existing owner/assistant conversations without creating or updating them."""
import json
import re

PRIVATE_NAME = re.compile(r"wxid[_-]|@chatroom|\b[0-9a-f]{16,}\b|[{}]", re.IGNORECASE)


def opaque_place_title(title, place_key, *, kind=None):
    title = title.strip()
    if not title or title in (place_key, place_key.partition(":")[2]):
        return True
    # Prefer structured metadata when available; fall back to legacy identifier heuristic.
    if kind == "synthetic":
        return True
    return bool(PRIVATE_NAME.search(title))


def paired_place_key(store, place_key: str) -> str | None:
    row = store.db.execute("SELECT value FROM meta WHERE key=?", (f"paired_place:{place_key}",)).fetchone()
    return json.loads(row[0]) if row else None


def paired_channel(ctx, source_id, seen_from, *, place=None):
    config = ctx.config.current.channels
    channels = {channel.id: channel for channel in config.channels if channel.enabled}
    pairs = config.pairings()
    target_id = pairs.get(source_id)
    if target_id is None and place:
        # Existing verified pairings remain readable until the operator changes a pairing or disables a channel.
        counterpart = paired_place_key(ctx.store, place)
        if counterpart and paired_place_key(ctx.store, counterpart) == place:
            candidate = counterpart.partition(":")[0]
            if candidate not in pairs:
                target_id = candidate
    source, target = channels.get(source_id), channels.get(target_id)
    if source is None or target is None or source.seen_from == target.seen_from:
        return None
    return source if source.seen_from == seen_from else target


def paired_owner_place(ctx, place_key: str) -> str | None:
    channel_id, _, _ = place_key.partition(":")
    assistant = paired_channel(ctx, channel_id, "assistant", place=place_key)
    if not assistant or channel_id != assistant.id:
        return None
    paired = paired_place_key(ctx.store, place_key)
    if paired and (owner := paired_channel(ctx, channel_id, "owner", place=place_key)):
        if paired.partition(":")[0] == owner.id and not ctx.is_owner_place(paired):
            return paired
    return None


def paired_assistant_place(ctx, place_key: str) -> str | None:
    paired = paired_place_key(ctx.store, place_key)
    if paired and paired_owner_place(ctx, paired) == place_key:
        return paired
    return None


def channel_pairs(ctx) -> dict[str, str]:
    """Symmetric channel pairing map merging channels.paired_with and routing.stand_in.channel_pairs."""
    cfg = ctx.config.current
    pairs = dict(cfg.channels.pairings())
    channels = {ch.id: ch for ch in cfg.channels.channels}
    candidates: dict[str, set[str]] = {}
    for left, right in cfg.routing.stand_in.channel_pairs.items():
        if left in pairs or right in pairs:
            continue
        source, target = channels.get(left), channels.get(right)
        if not source or not target or source.seen_from == target.seen_from:
            continue
        candidates.setdefault(left, set()).add(right)
        candidates.setdefault(right, set()).add(left)
    for src, targets in candidates.items():
        if len(targets) == 1:
            peer = next(iter(targets))
            if len(candidates.get(peer, ())) == 1:
                pairs[src] = peer
    return pairs


def stand_in_pairs(ctx):
    """Enabled owner -> assistant channels. Private overrides never affect group routing."""
    cfg = ctx.config.current
    channels = {ch.id: ch for ch in cfg.channels.channels if ch.enabled}
    global_pairs = cfg.channels.pairings()
    pairs = {owner: channels[peer] for owner, peer in global_pairs.items()
             if owner in channels and channels[owner].seen_from == "owner" and peer in channels}
    candidates = {}
    for left, right in cfg.routing.stand_in.channel_pairs.items():
        if left in global_pairs or right in global_pairs:
            continue
        source, target = channels.get(left), channels.get(right)
        if not source or not target or source.seen_from == target.seen_from:
            continue
        if source.seen_from == "assistant":
            source, target = target, source
        candidates.setdefault(source.id, set()).add(target.id)
    for owner, targets in candidates.items():
        if len(targets) == 1:
            pairs[owner] = channels[next(iter(targets))]
    return pairs


def paired_direct_assistant_place(ctx, place_key, *, person=None, event=None):
    """Only existing direct conversations on an explicitly paired, writable channel."""
    channel, _, peer = place_key.partition(":")
    source = ctx.store.places.get(place_key)
    if source and (source.kind != "direct" or source.attention == "folded"):
        return None
    if event:
        if (event.seen_from != "owner" or event.channel_id != channel or not event.place
                or event.place.kind != "direct" or event.place.id != peer or not event.sender):
            return None
        peer = event.sender.account
    elif not source:
        return None
    assistant = stand_in_pairs(ctx).get(channel)
    if (not assistant or not peer or peer == assistant.self_account
            or not ctx.outbound.cached_can_send(assistant)):
        return None
    if not person:
        person = (ctx.store.persons.get(source.peer_person_id) if source and source.peer_person_id
                  else ctx.store.person_by_account(channel, peer))
    if person and (person.is_owner or (source and source.peer_person_id and source.peer_person_id != person.id)):
        return None

    def resolve(account):
        key = f"{assistant.id}:{account}"
        place = ctx.store.places.get(key)
        if (not place or place.kind != "direct" or account == assistant.self_account
                or place.attention == "folded" or ctx.is_owner_place(key)):
            return None
        known = ctx.store.person_by_account(assistant.id, account)
        if known and (known.is_owner or (person and known.id != person.id)):
            return None
        if person and place.peer_person_id and place.peer_person_id != person.id:
            return None
        return key

    if direct := resolve(peer):
        return direct
    if person and person.confirmed_by_owner:
        others = {key for a in person.accounts if a.channel_id == assistant.id and (key := resolve(a.account))}
        if len(others) == 1:
            return others.pop()
    return None
