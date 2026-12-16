"""Bound the JSON sent with a delivery and publish its readable rule catalog."""
import logging

from hypo_agent.archive.guidance import catalog_id, compact_guide_notice, json_chars, publish_catalog
from hypo_agent.shared.text_budget import fit_text


log = logging.getLogger(__name__)


def budget_facts(ctx, delivery, facts, *, publish=False):
    limit = ctx.config.current.runtime.delivery_facts_max_chars
    if facts.get("type") == "guide_updated" and isinstance(guide := facts.get("guide"), dict):
        facts = {**facts, "guide": compact_guide_notice(guide, compact=json_chars(facts) > limit)}
    rules = facts.get("layered_rules", [])
    if publish:
        publish_catalog(ctx.store, delivery, rules)
    if json_chars(facts) <= limit:
        return facts

    bounded = dict(facts)
    soft = {key: bounded.pop(key) for key in ("recent_situation", "speaker_profiles", "owner_state") if key in bounded}
    # Keep the route and instructions intact. Drop oldest context rows first.
    if bounded.get("stand_in") or bounded.get("stand_in_candidate"):
        recent = list(bounded.get("recent_messages", []))
        while recent and json_chars(bounded) > limit:
            recent.pop(0)
            bounded["recent_messages"] = recent
    behavior = bounded.pop("behavior", None) or {}
    prior = bounded.get("prior_reply")
    if prior and "text" in prior:
        bounded["prior_reply"] = {key: value for key, value in prior.items() if key != "text"}
    place = bounded.get("place_context", {})
    place_fields = {key: place[key] for key in ("place_key", "kind", "title", "speak_policy") if key in place}
    if place:
        bounded["place_context"] = place_fields
    if profile := bounded.get("requester_profile"):
        bounded["requester_profile"] = {key: value for key, value in profile.items()
                                         if key in ("person_id", "name", "interaction_guidance")}

    positions = {rule["id"]: position for position, rule in enumerate(rules)}
    kept = {}
    if rules:
        kept = {rule["id"]: {key: value for key, value in rule.items() if key != "body"}
                for rule in rules if rule.get("hard_rules")}
        bounded["layered_rules"] = list(kept.values())
        bounded["guide_catalog"] = catalog_id(delivery)
    size = json_chars(bounded)
    if size > limit:
        if publish:
            log.warning("delivery facts required fields exceed budget dlv_id=%s chars=%d limit=%d",
                        delivery.id, size, limit)
        return bounded

    def add(mapping, key, value):
        nonlocal size
        # All optional fields are new keys. In compact JSON the only extra
        # delimiter is the comma before a non-first key.
        cost = json_chars(key) + 1 + json_chars(value) + bool(mapping)
        if size + cost > limit:
            return False
        mapping[key] = value
        size += cost
        return True

    for rule in rules:
        if rule["id"] in kept:
            continue
        entry = {key: value for key, value in rule.items() if key != "body"}
        cost = json_chars(entry) + bool(kept)
        if size + cost <= limit:
            size += cost
            kept[rule["id"]] = entry
    if kept:
        bounded["layered_rules"] = sorted(kept.values(), key=lambda row: positions[row["id"]])
    if len(kept) == len(rules):
        bounded.pop("guide_catalog", None)
    if not kept:
        bounded.pop("layered_rules", None)
    size = json_chars(bounded)
    for rule in rules:
        if rule["id"] in kept and "body" in rule:
            add(kept[rule["id"]], "body", rule["body"])
    if prior and "text" in prior:
        excerpt = prior["text"]
        if not add(bounded["prior_reply"], "text", excerpt):
            room = limit - size - 16
            if room > 200:
                add(bounded["prior_reply"], "text", fit_text(excerpt, room, how="context.messages"))
    for key in ("tone", "purpose", "tags", "watch_topics"):
        if key in place:
            add(place_fields, key, place[key])
    if profile:
        for key, value in profile.items():
            if key not in bounded["requester_profile"]:
                add(bounded["requester_profile"], key, value)
    for key, value in soft.items():
        add(bounded, key, value)
    for key, value in behavior.items():
        if "behavior" in bounded:
            add(bounded["behavior"], key, value)
        else:
            add(bounded, "behavior", {key: value})
    return bounded
