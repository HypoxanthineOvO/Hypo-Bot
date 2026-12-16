"""认人的实际查询结果，账号只保留替换后的显示方式。"""
from hypo_agent.schema import DetailEntity, LookupDetail


def lookup_detail(ctx, batch, event, person):
    channel = next((item for item in ctx.config.at(batch.config_version).channels.channels
                    if item.id == event.channel_id), None)
    channel_name = (channel.title if channel else "") or (
        "控制台" if event.channel_id == "console" else event.channel_id or "内部事件")
    level, source, relation_node = 0, "unknown", None
    if person and person.confirmed_by_owner:
        level, source = person.global_level, "global"
        if batch.tags.from_owner:
            source = "owner"
        else:
            bound = next((n for n in ctx.store.nodes.list(state="active", limit=None)
                          if batch.place_key in n.places), None)
            if bound:
                relation = next((r for r in person.relations if r.node_id == bound.id and r.level > level), None)
                if relation:
                    level, source = relation.level, "relation"
                    relation_node = DetailEntity(id=bound.id, name=bound.name)
    batch.tags.person.level = level
    return LookupDetail(channel=DetailEntity(id=event.channel_id or "internal",
        name=channel_name),
        account_display=person.name if person else "未登记的人",
        person=DetailEntity(id=person.id, name=person.name) if person else None,
        level=level, level_source=source, relation_node=relation_node,
        is_owner=batch.tags.from_owner, confirmed_by_owner=bool(person and person.confirmed_by_owner))
