import pytest
from hypo_agent.schema import OwnerTarget, PlaceTarget, PersonTarget


@pytest.mark.parametrize("mapped", [True, False])
def test_owner_topic_uses_tier_route_mapping_without_side_effects(ctx, mapped):
    cfg = ctx.config.current.notify
    cfg.info.topics = {"项目进展": "projects"}
    topic = "项目进展" if mapped else "未配置的主题"
    request = ctx.gate.owner_request("info", "项目记录", topic=topic)
    before, journal_count = cfg.model_dump(), len(ctx.store.journal.list())
    result = ctx.gate.resolve_topic(request, f"{cfg.info.channel_id}:{cfg.info.place_id}")
    assert result == ("projects" if mapped else None)
    assert cfg.model_dump() == before and not ctx.store.sends.list()
    assert len(ctx.store.journal.list()) == journal_count


def test_fallback_topic_does_not_inherit_primary_mapping(ctx):
    cfg = ctx.config.current.notify
    cfg.info.topics = {"项目进展": "primary-projects"}
    fallback = cfg.info.model_copy(update={"place_id": "topic-fallback", "topics": {}})
    cfg.fallbacks = [fallback]
    request = ctx.gate.owner_request("info", "记录", topic="项目进展")
    key = f"{fallback.channel_id}:{fallback.place_id}"
    assert ctx.gate.resolve_topic(request, key) is None
    fallback.topics = {"项目进展": "fallback-projects"}
    assert ctx.gate.resolve_topic(request, key) == "fallback-projects"


@pytest.mark.parametrize("kind", ["no_topic", "place", "person", "unknown_place"])
def test_non_owner_or_unmapped_place_has_no_topic(ctx, kind):
    cfg = ctx.config.current.notify
    cfg.info.topics = {"项目进展": "projects"}
    request = ctx.gate.owner_request("info", "记录", topic="项目进展")
    place = f"{cfg.info.channel_id}:{cfg.info.place_id}"
    if kind == "no_topic":
        request.target = OwnerTarget(owner_tier="info")
    elif kind == "place":
        request.target = PlaceTarget(place=place)
    elif kind == "person":
        request.target = PersonTarget(person_id=ctx.owner().id)
    else:
        place = "sim_qq:not-a-notification-route"
    assert ctx.gate.resolve_topic(request, place) is None
