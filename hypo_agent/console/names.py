"""配置没有标题时只给人话兜底，不把渠道标识当名字。"""
from hypo_agent.schema import SYSTEM_MODULE_ID, SYSTEM_MODULE_NAME

UNJUDGED_CATEGORY_ID = 'unknown'
UNJUDGED_CATEGORY_NAME = '暂未判断'


def node_catalog(ctx, nodes=None):
    if nodes is None:
        nodes = ctx.store.nodes.list(limit=None)
    names = {node.id: node.name + ('（已归档）' if node.state == 'archived' else '') for node in nodes}
    names[SYSTEM_MODULE_ID] = SYSTEM_MODULE_NAME
    director = next((node for node in nodes if node.kind == 'director'), None)
    names['director'] = names[director.id] if director else '办公室主任'
    return names


def node_facets(ctx):
    names = node_catalog(ctx)
    # Incoming targets and journal refs can name a node missing from the current directory.
    for (node_id,) in ctx.store.db.execute("""
        SELECT json_extract(data,'$.payload.to') FROM events WHERE json_type(data,'$.payload.to')='text'
        UNION
        SELECT json_extract(data,'$.refs.node_id') FROM journal WHERE json_type(data,'$.refs.node_id')='text'
    """):
        if node_id:
            names.setdefault(node_id, '未登记的节点')
    return names


def channel_name(channel):
    if channel is None:
        return '内部事件'
    return channel.title or channel.id
