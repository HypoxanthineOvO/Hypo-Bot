"""花名册解析、本人通知路由以及入站消息的来源核对。"""
import json

from hypo_agent.schema import AgentError
from hypo_agent.shared.channels import channel_for_id as channel_for, sendable
from hypo_agent.store.timeline import message_id_matches

from .models import NoticeHandle

TELEGRAM = {"tg", "sim_tg"}
AGENT_ALIASES = frozenset({"agent", "director", "super-agent", "super_agent", "主任"})


def is_agent_target(to: str) -> bool:
    return to.strip().casefold() in AGENT_ALIASES


def owner_routes(ctx):
    cfg = ctx.config.current.notify
    routes = [f"{route.channel_id}:{route.place_id}"
              for route in (cfg.important, cfg.info, *cfg.fallbacks)]
    return [place for place in dict.fromkeys([*routes, "console:owner"]) if sendable(ctx, place)]


def resolve(ctx, to, *, direct_notice=False):
    to = to.strip()
    name = to.casefold()
    if name == "owner" or name == ctx.owner().name.casefold():
        return owner_routes(ctx), True

    channel_id, sep, place_id = to.partition(":")
    explicit = sep and place_id and any(
        channel.id == channel_id for channel in ctx.config.current.channels.channels)
    if explicit or ctx.store.places.get(to) or to == "console:owner":
        places = [to]
    else:
        persons = [person for person in ctx.store.persons.list(limit=None)
                   if name in (person.name.casefold(), person.id.casefold())]
        if len(persons) > 1:
            raise AgentError("invalid_request", "花名册里有多位同名的人，请指定场所编号")
        if persons:
            places = [card.place_key for card in ctx.store.places.list(
                kind="direct", peer_person_id=persons[0].id, limit=None)]
        else:
            places = [card.place_key for card in ctx.store.places.list(limit=None)
                      if card.title.casefold() == name]
        if not places:
            raise AgentError("not_found", "花名册里找不到目标或对方的私聊场所")

    candidates = [key for key in places if sendable(ctx, key)]
    if direct_notice:
        candidates = places
    if not candidates:
        raise AgentError("invalid_request", "目标没有启用的可发送场所")
    latest = dict(ctx.store.db.execute("""
        SELECT json_extract(data,'$.channel_id') || ':' || json_extract(data,'$.place.id'),
               max(julianday(json_extract(data,'$.occurred_at')))
        FROM events
        WHERE json_extract(data,'$.channel_id') || ':' || json_extract(data,'$.place.id')
          IN (SELECT value FROM json_each(?))
        GROUP BY 1
        """, (json.dumps(candidates),)))
    return [max(candidates, key=lambda key: (latest.get(key) or 0, key))], False


def notice_for(place_key, snd_id, message_id):
    channel_id, _, place_id = place_key.partition(":")
    chat_id = thread_id = None
    if channel_id in TELEGRAM:
        chat_id, _, thread_id = place_id.partition(":")
    return NoticeHandle(channel_id=channel_id, place_key=place_key, snd_id=snd_id,
                        message_id=message_id, chat_id=chat_id or None, thread_id=thread_id or None)


def matches_quote(notice, quote):
    return bool(quote and (quote == notice.snd_id or
                message_id_matches(quote, notice.message_id) or
                (notice.message_id and message_id_matches(notice.message_id, quote))))


def owner_event(ctx, event):
    if event.channel_id == "console":
        return event.sender.account == "console-owner"
    if event.from_self and event.seen_from == "owner":
        return True
    return any(ref.channel_id == event.channel_id and ref.account == event.sender.account
               for ref in ctx.owner().accounts)
