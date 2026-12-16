"""Match confirmed policies and project only the fields each consumer needs."""
import json

from hypo_agent.store.labels import registered_rule
from hypo_agent.schema import AgentError, ArchiveItem, ArchiveReadResult, guide_scopes
from hypo_agent.shared.text_budget import DELIVERY_FACTS_CHARS

from .policy import source_labels


SCOPE_PRIORITY = ("person", "place", "tag", "node", "global")
INLINE_GUIDE_CHARS = 160


def place_tags(cards):
    return {value.strip().casefold() for card in cards if card
            for value in (*card.tags, *card.watch_topics) if value.strip()}


def distributable(ctx, guide):
    # The approved policy may be shared in its scope. Its evidence stays in the archive.
    return all(label.node_id is None and (rule := registered_rule(ctx.store, label))
               and not rule.never and rule.scope == "global" and rule.min_level == 0
               for label in source_labels(ctx, guide.source_refs))


LANE_PREFIX = "nd_director_lane_"


def node_scope_ids(store, node) -> set[str]:
    """Node ids whose node-scoped guides apply: a director lane shares the primary director's."""
    ids = {node.id}
    if node.id.startswith(LANE_PREFIX):
        ids.update(item.id for item in store.nodes.list(limit=None)
                   if item.kind == "director" and not item.id.startswith(LANE_PREFIX))
    return ids


def private_director_node(ctx, node):
    if node.kind == "director" and not ctx.config.current.gate.enforce_label_levels:
        return node.id
    return None


def private_director_delivery(ctx, node, delivery):
    from hypo_agent.shared.provenance import _is_all_owner_delivery

    node_id = private_director_node(ctx, node)
    if (node_id and delivery.reply_place and ctx.is_owner_place(delivery.reply_place)
            and _is_all_owner_delivery(ctx, delivery)):
        return node_id
    return None


def private_node_guide(guide, node_id):
    return bool(node_id and guide_scopes(guide) == (f"node:{node_id}",))


def _sources_before(store, guide, before):
    for ref in guide.source_refs:
        if ref.startswith("qt_"):
            quote = store.quotes.get(ref)
            if not quote or quote.at >= before:
                return False
            ref = quote.event_id
        event = store.events.get(ref)
        if not event or event.occurred_at >= before or event.received_at >= before:
            return False
    return True


def match_guides(ctx, *, places=(), tags=(), people=(), node_id=None, include_global=False,
                 before=None, private_node_id=None, node_ids=None):
    targets = {"person": set(people), "place": set(places), "tag": set(tags),
               "node": set(node_ids) if node_ids is not None else {node_id} if node_id else set()}
    matches = []
    for guide in ctx.store.guides.list(limit=None):
        if before is not None and guide.confirmed_at >= before:
            guide = next((prior for prior in reversed(ctx.store.guides.history(guide.id))
                          if prior.confirmed_at < before), None)
            if guide is None:
                continue
        matched = {}
        for scope in guide_scopes(guide):
            layer, _, target = scope.partition(":")
            if (scope == "global" and include_global) or target in targets.get(layer, ()):
                matched.setdefault(layer, []).append(target)
        if not matched:
            continue
        if before is not None and not _sources_before(ctx.store, guide, before):
            continue
        if not private_node_guide(guide, private_node_id) and not distributable(ctx, guide):
            continue
        scopes = [f"{layer}:{target}" if target else layer for layer in SCOPE_PRIORITY
                  for target in sorted(matched.get(layer, ()))]
        matches.append((guide, scopes))
    return sorted(matches, key=lambda item: (SCOPE_PRIORITY.index(item[1][0].partition(":")[0]), item[0].id))


def guide_index(guide, scopes):
    objects = {}
    for scope in scopes:
        layer, _, target = scope.partition(":")
        if target:
            field = {"person": "person_id", "place": "place_key", "tag": "tag", "node": "node_id"}[layer]
            objects.setdefault(field, []).append(target)
    entry = {"id": guide.id, "version": guide.version,
             "title": guide.title or guide.summary or guide.id,
             "matched_layers": list(dict.fromkeys(scope.partition(":")[0] for scope in scopes))}
    if objects:
        entry["matched_objects"] = objects
    return entry


def json_chars(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def compact_guide_notice(data, *, compact=False):
    body = data.get("body") or data.get("summary") or ""
    short = len(body) <= INLINE_GUIDE_CHARS
    if short and not compact:
        return data
    notice = {"id": data["id"], "version": data["version"], "title": data.get("title") or ""}
    if short and body:
        notice["body"] = body
    if rules := (data.get("parameters") or {}).get("reply_rules"):
        notice["parameters"] = {"reply_rules": rules}
    return notice


def guide_update_facts(guide, *, max_chars=DELIVERY_FACTS_CHARS):
    data = guide.model_dump(mode="json")
    facts = {"type": "guide_updated", "guide": data}
    facts["guide"] = compact_guide_notice(data, compact=json_chars(facts) > max_chars)
    return facts


PROJECTION_KINDS = {"guide_policy", "guide_catalog"}
POLICY_PREFIX = "guide:"


def catalog_id(delivery):
    return f"{delivery.id}:guides"


def publish_catalog(store, delivery, rules):
    entries = {row["id"]: {key: value for key, value in row.items() if key not in ("body", "hard_rules", "chime_in")}
               for row in rules}
    if entries or delivery.attempts > 1:
        store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (
            catalog_id(delivery), json.dumps({"attempt": delivery.attempts, "rules": entries}, ensure_ascii=False)))


def read_projection(ctx, node, delivery, identifier):
    catalog = identifier == catalog_id(delivery)
    if not catalog and not identifier.startswith(POLICY_PREFIX):
        return None
    if delivery.status != "submitted":
        raise AgentError("forbidden", "判断方式目录仅供当前派送使用")
    row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (catalog_id(delivery),)).fetchone()
    published = json.loads(row[0]) if row else {}
    if published.get("attempt") != delivery.attempts:
        raise AgentError("forbidden", "判断方式目录仅供当前派送使用")
    entries = published["rules"]
    if node.kind == "chat" and delivery.reply_place not in node.places:
        entries = {key: value for key, value in entries.items()
                   if set(value["matched_layers"]) <= {"global", "node"}}
    if catalog:
        return ArchiveReadResult(item=ArchiveItem(id=identifier, kind="guide_catalog",
                                                   data={"rules": list(entries.values())}, labels=[]))
    guide_id = identifier.removeprefix(POLICY_PREFIX)
    if not (entry := entries.get(guide_id)):
        raise AgentError("forbidden", "这份判断方式未列入本轮目录")
    guide = ctx.store.guides.get(guide_id)
    if not guide or guide.version != entry["version"]:
        guide = next((past for past in ctx.store.guides.history(guide_id) if past.version == entry["version"]), None)
    if guide is None or not (distributable(ctx, guide)
            or private_node_guide(guide, private_director_delivery(ctx, node, delivery))):
        raise AgentError("forbidden", "这份判断方式的发布版本已不可用")
    data = {**entry, "body": guide.body}
    if guide.summary:
        data["summary"] = guide.summary
    if guide.parameters:
        data["parameters"] = guide.parameters.model_dump(mode="json", exclude_none=True)
    return ArchiveReadResult(item=ArchiveItem(id=identifier, kind="guide_policy", data=data, labels=[]))
