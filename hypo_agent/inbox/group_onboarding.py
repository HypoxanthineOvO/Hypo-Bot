"""Queue one director check-in for each unconfigured assistant group."""
from hypo_agent.judge.input_privacy import system_brief
from hypo_agent.shared.paired_places import PRIVATE_NAME, paired_place_key


def display(value, accounts, *, limit=60):
    if not value or value.strip() in accounts or PRIVATE_NAME.search(value):
        return ""
    return system_brief(value, accounts, limit)


def related_places(ctx, event, place):
    yield place
    yielded = {place.place_key}
    paired_key = paired_place_key(ctx.store, place.place_key)
    for channel in ctx.config.current.channels.channels:
        if channel.seen_from != "owner" or not channel.enabled:
            continue
        keys = [f"{channel.id}:{event.place.id}"]
        if paired_key and paired_key.partition(":")[0] == channel.id:
            keys.append(paired_key)
        for key in keys:
            if key not in yielded and (card := ctx.store.places.get(key)) and card.kind == "group":
                yielded.add(key)
                yield card


def group_summary(ctx, event, place):
    places = list(related_places(ctx, event, place))
    recent = [row.event for card in places for row in ctx.store.search_timeline(place_key=card.place_key, limit=30)
              if row.event and row.event.sender and row.event.kind == "message"
              and not (row.event.seen_from == "assistant" and row.event.from_self)]
    accounts = {event.place.id, *ctx.store.account_names(), *(message.sender.account for message in recent)}
    title = next((name for card in places if (name := display(card.title, accounts, limit=100))), "")
    title = title or display(event.place.title, accounts, limit=100)
    known, unknown = {}, {}
    for card in places:
        for member in card.profile.key_members if card.profile else ():
            person = ctx.store.persons.get(member.person_id)
            if person and person.confirmed_by_owner and (name := display(person.name, accounts)):
                known[name] = None
    for message in recent:
        person, _, _ = ctx.switchboard.identify(message, fast=False)
        if person and person.confirmed_by_owner:
            if name := display(person.name, accounts):
                known[name] = None
        elif name := display(message.sender.display_name, accounts):
            unknown[name] = None
    return title, list(known)[:12], [name for name in unknown if name not in known][:12]


async def queue_group_checkins(inbox, events):
    ctx = inbox.ctx
    for event in reversed(events):
        if (event.kind != "message" or event.seen_from != "assistant" or event.from_self
                or event.passive_system
                or not event.place or event.place.kind != "group"):
            continue
        key = f"{event.channel_id}:{event.place.id}"
        place = ctx.store.places.get(key) or inbox.observe_place(event)
        if place.speak_policy is not None or place.allow_assistant_speak is not None:
            continue
        # The marker and internal event commit in the same inbox transaction.
        marker = ctx.store.db.execute("INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)",
                                      (f"group_onboarded:{key}", "true"))
        if not marker.rowcount:
            continue
        title, known, unknown = group_summary(ctx, event, place)
        group = f"「{title}」" if title else "一个群"
        summary = (
            f"助手刚收到{group}的消息。\n"
            f"已确认的群成员：{'、'.join(known) or '暂未识别'}。\n"
            f"待确认的群成员：{'、'.join(unknown) or '暂无可辨认的昵称'}。\n"
            "请私下向老板确认这个群是否允许助手发言，还是保持静默，群是做什么的、说话用什么语气，"
            "以及有哪些人需要补登记。有待确认的昵称时，请问老板分别是谁。"
        )
        await inbox.internal("system", f"group_onboarded:{event.id}", {
            "to": "director", "type": "group_onboarding", "expect": "note",
            "summary": summary, "source_event_id": event.id,
        })
