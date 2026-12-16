from hypo_agent.schema import Facet, FacetsResponse, TRACE_RESULT_NAMES, SYSTEM_MODULE_ID, SYSTEM_MODULE_NAME
from .inventory import load_inventory
from .names import channel_name, node_facets, UNJUDGED_CATEGORY_ID, UNJUDGED_CATEGORY_NAME
from .categories import (INTERNAL_CATEGORY_ID, INTERNAL_CATEGORY_NAME,
                         UNJUDGED_ROUTED_ID, UNJUDGED_ROUTED_NAME)


def facets(ctx):
    config = ctx.config.current
    class_names = dict(getattr(config.gate, 'info_class_names', {}))
    for rule in ctx.store.rules.list():
        class_names.setdefault(rule.info_class, '未命名信息类别')
    places = {p.place_key: p.title for p in ctx.store.places.list()}
    places.setdefault('console:owner', '控制台')
    channels = {c.id: channel_name(c) for c in config.channels.channels}
    channels.setdefault('console', '控制台')
    categories = {**config.judges.categories, UNJUDGED_CATEGORY_ID: UNJUDGED_CATEGORY_NAME,
                  INTERNAL_CATEGORY_ID: INTERNAL_CATEGORY_NAME, UNJUDGED_ROUTED_ID: UNJUDGED_ROUTED_NAME}
    modules = {module.id: module.name for module in load_inventory(ctx).modules}
    modules[SYSTEM_MODULE_ID] = SYSTEM_MODULE_NAME
    groups = dict(categories=categories,
        nodes={id: name for id, name in node_facets(ctx).items() if id != 'director'},
        persons={p.id: p.name for p in ctx.store.persons.list()},
        outcomes={'ok': '成功', 'skipped': '跳过', 'blocked': '拦下', 'failed': '失败'},
        info_classes=class_names,
        capabilities={c.id: c.title for c in config.capabilities.capabilities},
        places=places, channels=channels, results=TRACE_RESULT_NAMES, modules=modules)
    return FacetsResponse(**{name: [Facet(id=id, name=title) for id, title in values.items()]
                            for name, values in groups.items()})
