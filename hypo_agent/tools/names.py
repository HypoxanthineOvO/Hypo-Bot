"""只查本地卡片和返回值，为工具摘要取可读的名字。"""
from .wording import human

ARCHIVES = (("objects", "对象档案"), ("quotes", "原话"), ("guides", "判断方式"),
            ("persons", "人物条目"), ("nodes", "节点档案"), ("files", "附件"),
            ("state_refs", "当前状态索引"))
KINDS = dict(object="对象档案", quote="原话", guide="判断方式", person="人物条目",
             node="节点档案", file="附件", state_ref="当前状态索引")
TIERS = {"important": "重要档", "nightly": "晚间汇总档", "info": "信息档"}


def card_name(ctx, table, id, fallback):
    card = getattr(ctx.store, table).get(id) if isinstance(id, str) else None
    return human(getattr(card, "title", None) or getattr(card, "name", None), fallback)


def archive_name(ctx, id, item=None):
    if isinstance(item, dict):
        data = item.get("data", {})
        if isinstance(data, dict):
            title = data.get("title") or data.get("name")
            if title:
                return human(title, "档案")
        fallback = KINDS.get(item.get("kind"), "档案")
    else:
        fallback = "档案"
    if isinstance(id, str):
        for table, kind in ARCHIVES:
            card = getattr(ctx.store, table).get(id)
            if card:
                return human(getattr(card, "title", None) or getattr(card, "name", None), kind)
    return fallback


def target_name(ctx, target):
    if not isinstance(target, dict):
        return "发往指定场所"
    if target.get("owner_tier"):
        return "发给你本人（" + TIERS.get(target["owner_tier"], "通知档") + "）"
    if target.get("person_id"):
        person = ctx.store.persons.get(target["person_id"]) if isinstance(target["person_id"], str) else None
        return "发给你本人" if person and person.is_owner else "发给" + human(
            getattr(person, "name", None), "指定联系人")
    key = target.get("place")
    place = ctx.store.places.get(key) if isinstance(key, str) else None
    peer = ctx.store.persons.get(place.peer_person_id) if place and place.peer_person_id else None
    if isinstance(key, str) and key.startswith("console:"):
        return "发给你本人（控制台）"
    if peer and peer.is_owner:
        return "发给你本人"
    return "发往" + human(getattr(place, "title", None), "指定场所")


def capability_name(ctx, id):
    capability = next((item for item in ctx.config.current.capabilities.capabilities if item.id == id), None)
    return human(getattr(capability, "title", None), "所选能力")
