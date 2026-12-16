"""Literal recall over stored cards and their explicit links."""
from hypo_agent.schema import guide_scopes
from .guidance import place_tags


def source_refs(kind, obj):
    return [obj.event_id] if kind == "quote" else getattr(obj, "source_refs", [])


def quote_observed_at(ctx, quote):
    if quote.as_of is not None:
        return quote.as_of
    event = ctx.store.events.get(quote.event_id)
    return event.occurred_at if event else quote.at


def in_scope(ctx, args, kind, identifier, obj):
    if not (args.object_id or args.person_id or args.place_key):
        return True
    objects, people, places = set(), set(), set()
    event_ids = set()
    if kind == "object":
        objects.add(identifier)
        if obj.judge_context:
            people.update(obj.judge_context.person_ids)
            places.update(obj.judge_context.place_keys)
    elif kind == "person":
        people.add(identifier)
    elif kind == "node":
        places.update(obj.places)
    elif kind == "guide":
        tags = place_tags((ctx.store.places.get(args.place_key),)) if args.place_key else set()
        for scope in guide_scopes(obj):
            layer, _, target = scope.partition(":")
            if layer == "place":
                places.add(target)
            elif layer == "person":
                people.add(target)
            elif layer == "tag" and target in tags:
                places.add(args.place_key)

    def add_quote(quote):
        # Quote attachments are exact identifiers, not a match on names in its body.
        objects.update(quote.attached_to)
        people.update(quote.attached_to)
        places.update(quote.attached_to)
        people.add(quote.speaker)
        event_ids.add(quote.event_id)

    if kind == "quote":
        add_quote(obj)
    else:
        for ref in source_refs(kind, obj):
            if ref.startswith("evt_"):
                event_ids.add(ref)
            elif ref.startswith("qt_") and (quote := ctx.store.quotes.get(ref)):
                add_quote(quote)

    if args.object_id and args.object_id not in objects:
        return False
    if (args.person_id and args.person_id not in people) or (args.place_key and args.place_key not in places):
        person = ctx.store.persons.get(args.person_id) if args.person_id else None
        accounts = {(account.channel_id, account.account) for account in person.accounts} if person else set()
        for ref in event_ids:
            if not (event := ctx.store.events.get(ref)):
                continue
            if event.channel_id and event.place:
                places.add(f"{event.channel_id}:{event.place.id}")
            if person and ((event.sender and (event.channel_id, event.sender.account) in accounts)
                           or (event.channel_id == "console" and person.is_owner)):
                people.add(person.id)
    return (not args.person_id or args.person_id in people) and (not args.place_key or args.place_key in places)
