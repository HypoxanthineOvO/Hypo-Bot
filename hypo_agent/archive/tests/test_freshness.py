from datetime import timedelta

import pytest
from pydantic import ValidationError, create_model

from hypo_agent.schema import (AgentError, ArchiveReadArgs, ArchiveSearchArgs, ArchiveWriteArgs, Delivery,
    Event, Label, Model, NodeCard, ObjectCard, Rule, ToolInvocation, new_id)


async def test_legacy_archive_json_keeps_its_shape_and_gets_an_unclassified_hint(ctx):
    node = ctx.nodes.director()
    card = ObjectCard(id="obj_legacy", type="project", title="旧版卡片", body="旧库",
        source_refs=["evt_old"], version=1, updated_at=ctx.now() - timedelta(days=90))
    legacy = card.model_dump_json()
    assert "temporal_kind" not in legacy and "as_of" not in legacy
    ctx.store.db.execute("INSERT INTO objects(id,data) VALUES(?,?)", (card.id, legacy))
    assert ctx.store.objects.require(card.id) == card
    item = (await ctx.archive.search(ArchiveSearchArgs(query="旧版卡片"), node.id)).items[0]
    assert item == (await ctx.archive.read(ArchiveReadArgs(id=card.id), node.id)).item
    assert item.data == card.model_dump(mode="json")
    assert item.freshness.temporal_kind == "unclassified" and not item.freshness.stale
    assert item.freshness.as_of is None and "查一手来源" in item.freshness.freshness_hint


def test_rollback_requires_a_copy_without_written_temporal_fields(ctx):
    temporal_fields = {"temporal_kind", "as_of", "expires_at", "superseded_by"}
    legacy_card = create_model("LegacyObjectCard", __base__=Model, **{
        name: (field.annotation, field) for name, field in ObjectCard.model_fields.items()
        if name not in temporal_fields
    })
    now = ctx.now()
    compatible = ObjectCard(id="obj_rollback", type="project", title="项目", body="说明",
                            source_refs=["evt_old"], updated_at=now, version=1)
    assert ObjectCard.model_validate_json(legacy_card.model_validate_json(compatible.model_dump_json())
                                          .model_dump_json()) == compatible
    written = compatible.model_copy(update={"temporal_kind": "ephemeral_state", "as_of": now,
                                            "expires_at": now + timedelta(days=1), "superseded_by": "obj_new"})
    with pytest.raises(ValidationError) as exc:
        legacy_card.model_validate_json(written.model_dump_json())
    assert {tuple(error["loc"]) for error in exc.value.errors() if error["type"] == "extra_forbidden"} == {
        (key,) for key in temporal_fields}


async def test_search_filters_stale_before_limit_but_history_and_direct_read_keep_records(ctx):
    node = ctx.nodes.director()
    now = ctx.now()
    old = now - timedelta(days=40)

    async def write(name, **fields):
        result = await ctx.archive.write(ArchiveWriteArgs(kind="object", source_refs=["evt_source"],
            data={"type": "project", "title": "时效检索", "body": name, **fields}), node.id, "system")
        return result.id

    expired = await write("过期", temporal_kind="ephemeral_state", as_of=now - timedelta(days=2), expires_at=now)
    aged = await write("陈旧", temporal_kind="status_snapshot", as_of=old)
    stable = await write("长期", temporal_kind="stable_fact", as_of=old)
    replacement = await write("现有快照", temporal_kind="ephemeral_state", as_of=old,
                              expires_at=now + timedelta(days=2))
    replaced = await write("被替代", as_of=now, temporal_kind="ephemeral_state", superseded_by=replacement)

    async def search(**kwargs):
        return (await ctx.archive.search(ArchiveSearchArgs(query="时效检索", kinds=["object"], **kwargs),
                                         node.id)).items

    assert [item.id for item in await search(limit=1)] == [stable]
    assert [item.id for item in await search()] == [stable, replacement]
    history = {item.id: item for item in await search(include_stale=True)}
    assert history.keys() == {expired, aged, stable, replacement, replaced}
    for identifier, reason in ((expired, "expired"), (aged, "aged"), (replaced, "superseded")):
        item = (await ctx.archive.read(ArchiveReadArgs(id=identifier), node.id)).item
        assert item == history[identifier] and item.freshness.stale
        assert item.freshness.reason == reason and "一手来源" in item.freshness.freshness_hint
    assert history[aged].freshness.age_days == 40
    assert history[replaced].superseded_by == replacement
    assert history[stable].freshness.temporal_kind == "stable_fact"
    assert history[stable].freshness.as_of == old and "长期事实" in history[stable].freshness.freshness_hint


async def test_snapshot_writes_follow_evidence_time_and_do_not_renew_on_lifecycle_edit(ctx, active_delivery):
    node, delivery = active_delivery
    now = ctx.now()

    def source(at):
        event = Event(id=new_id("evt"), kind="message", dedup_key=new_id("evt"), bat_id=new_id("bat"),
                      occurred_at=at, received_at=now)
        ctx.store.events.put(event)
        return event.id

    async def write(key, event_id, **data):
        result = await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id=key,
            name="archive.write", arguments={"kind": "object", "source_refs": [event_id], "data": data}))
        return result["id"]

    observed = now - timedelta(days=35)
    old_event = source(observed)
    current_event = source(now)
    snapshot = await write("original", old_event, type="project_progress", title="阶段", body="待测试",
                           temporal_kind="ephemeral_state")
    assert ctx.store.objects.require(snapshot).as_of == observed
    await write("metadata", current_event, id=snapshot, expires_at=(now + timedelta(days=2)).isoformat())
    assert ctx.store.objects.require(snapshot).as_of == observed
    assert ctx.store.objects.require(snapshot).source_refs == [old_event, current_event]
    await write("new-observation", current_event, id=snapshot, body="测试完成")
    assert ctx.store.objects.require(snapshot).as_of == now
    original, marked = ctx.store.objects.history(snapshot)
    assert original.as_of == marked.as_of == observed


async def test_tool_replay_rechecks_freshness_when_time_advances(ctx, active_delivery):
    node, delivery = active_delivery
    now = ctx.now()
    obj = ObjectCard(id="obj_clock", type="project", title="时钟检验", body="当时进度",
        source_refs=["evt_old"], version=1, updated_at=now, temporal_kind="ephemeral_state",
        as_of=now, expires_at=now + timedelta(hours=25))
    ctx.store.objects.put(obj)

    async def call(key, tool, args):
        return await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id=key,
            name=f"archive.{tool}", arguments=args))

    read = {"id": obj.id}
    query = {"query": obj.title}
    assert (await call("read", "read", read))["item"]["freshness"]["age_days"] == 0
    assert (await call("search", "search", query))["items"]
    assert (await call("history", "search", {**query, "include_stale": True}))["items"]
    ctx.clock_offset_s += 24 * 3600
    assert (await call("search", "search", query))["items"][0]["freshness"]["age_days"] == 1
    ctx.clock_offset_s += 2 * 3600
    assert (await call("read", "read", read))["item"]["freshness"]["reason"] == "expired"
    with pytest.raises(AgentError, match="请重新查询"):
        await call("search", "search", query)
    assert (await call("history", "search", {**query, "include_stale": True}))["items"][0]["freshness"]["stale"]


async def test_state_quote_uses_original_event_time_even_when_archived_later(ctx):
    node = ctx.nodes.director()
    now = ctx.now()
    observed = now - timedelta(days=45)
    event = Event(id=new_id("evt"), kind="message", dedup_key=new_id("evt"), bat_id=new_id("bat"),
                  occurred_at=observed, received_at=now)
    ctx.store.events.put(event)
    saved = await ctx.archive.write(ArchiveWriteArgs(kind="quote", source_refs=[event.id], data={
        "speaker": ctx.owner().id, "event_id": event.id, "text": "测试服务当时在线", "temporal_kind": "status_snapshot",
    }), node.id, "system")
    item = (await ctx.archive.read(ArchiveReadArgs(id=saved.id), node.id)).item
    assert item.freshness.as_of == observed and item.freshness.reason == "aged"
    assert not (await ctx.archive.search(ArchiveSearchArgs(query="当时在线"), node.id)).items


@pytest.mark.parametrize("time_source", ["explicit", "original_event", "quote_at"])
async def test_quote_and_derived_snapshot_use_the_same_observation_time(ctx, time_source):
    node = ctx.nodes.director()
    now = ctx.now()
    observed = now - timedelta(days=40)
    event = Event(id=new_id("evt"), kind="message", dedup_key=new_id("evt"), bat_id=new_id("bat"),
                  occurred_at=observed + (timedelta(days=10) if time_source == "explicit" else timedelta()),
                  received_at=now)
    if time_source != "quote_at":
        ctx.store.events.put(event)
    quote_data = {"text": "测试机已下线", "event_id": event.id, "speaker": ctx.owner().id}
    if time_source == "explicit":
        quote_data["as_of"] = observed
    elif time_source == "quote_at":
        quote_data["at"] = observed
    quote = await ctx.archive.write(ArchiveWriteArgs(kind="quote", data=quote_data, source_refs=[event.id]),
                                    node.id, "system")
    card = await ctx.archive.write(ArchiveWriteArgs(kind="object", source_refs=[quote.id], data={
        "type": "project_progress", "title": "下线快照", "body": "测试机已下线", "temporal_kind": "ephemeral_state",
    }), node.id, "system")
    for identifier in (quote.id, card.id):
        item = (await ctx.archive.read(ArchiveReadArgs(id=identifier), node.id)).item
        assert item.freshness.as_of == observed and item.freshness.age_days == 40
    assert ctx.store.objects.require(card.id).as_of == observed
    assert not (await ctx.archive.search(ArchiveSearchArgs(query="下线快照"), node.id)).items


@pytest.mark.parametrize("has_evidence", [True, False])
async def test_metadata_edit_does_not_renew_legacy_progress_cards(ctx, has_evidence):
    node = ctx.nodes.director()
    now = ctx.now()
    old_event, edit_event = [
        Event(id=new_id("evt"), kind="message", dedup_key=new_id("evt"), bat_id=new_id("bat"),
              occurred_at=at, received_at=now) for at in (now - timedelta(days=40), now)
    ]
    if has_evidence:
        ctx.store.events.put(old_event)
    ctx.store.events.put(edit_event)
    card = ObjectCard(id="obj_legacy_progress", type="project_progress", title="进展卡", body="尚未处理",
                      source_refs=[old_event.id], updated_at=now, version=1)
    ctx.store.objects.put(card)
    before = ctx.archive.read_item(card.id, node.id).freshness
    await ctx.archive.write(ArchiveWriteArgs(kind="object", source_refs=[edit_event.id], data={
        "id": card.id, "title": "进展卡更正标题", "labels": [{"info_class": "chitchat"}],
    }), node.id, "system")
    after = ctx.archive.read_item(card.id, node.id).freshness
    assert after.as_of == before.as_of == (old_event.occurred_at if has_evidence else None)
    assert after.reason == before.reason == ("aged" if has_evidence else "undated")
    stored = ctx.store.objects.require(card.id)
    assert stored.source_refs == ([old_event.id, edit_event.id] if has_evidence else [old_event.id])


async def test_historical_search_hides_replacement_ids_at_a_lower_label_level(ctx):
    node = ctx.nodes.director()
    place = ctx.store.places.list()[0]
    place.audience_level = 0
    ctx.store.places.put(place)
    chat = NodeCard(id=new_id("nd"), kind="chat", name="时效检验", scope="检索", places=[place.place_key])
    ctx.store.nodes.put(chat)
    public, private = [ObjectCard(id=new_id("obj"), type="project", title=title, body="试验",
        source_refs=["evt_source"], version=1, updated_at=ctx.now(), labels=[Label(info_class=label)])
        for title, label in (("公开进度", "chitchat"), ("私有进度", "money"))]
    ctx.store.objects.put(public)
    ctx.store.objects.put(private)

    async def replace(old, target):
        return await ctx.archive.write(ArchiveWriteArgs(kind="object", data={"id": old.id, "superseded_by": target.id},
            source_refs=["evt_source"]), node.id, "system")

    await replace(public, private)
    with pytest.raises(AgentError, match="不能形成循环"):
        await replace(private, public)
    result = await ctx.archive.search(ArchiveSearchArgs(query="进度", include_stale=True), chat.id)
    item, = result.items
    assert item.id == public.id and item.status is None and not item.freshness.stale
    assert item.freshness.reason != "superseded"
    assert (await ctx.archive.search(ArchiveSearchArgs(query="进度"), chat.id)).items == [item]
    assert (await ctx.archive.read(ArchiveReadArgs(id=public.id), chat.id)).item == item
    assert item.superseded_by is None and "superseded_by" not in item.data
    assert not (await ctx.archive.search(ArchiveSearchArgs(query=private.id, include_stale=True), chat.id)).items


async def test_delivery_permissions_cover_link_targets_on_read_search_and_replay(ctx):
    place = ctx.store.places.list()[0]
    place.audience_level = 4
    ctx.store.places.put(place)
    chat = ctx.store.nodes.put(NodeCard(id=new_id("nd"), kind="chat", name="权限测试",
                                       scope="查档", places=[place.place_key]))
    delivery = ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=chat.id,
        reply_place=place.place_key, expect="reply", status="submitted", events=[]))
    target = ObjectCard(id="obj_target", type="project", title="替代记录", body="新",
        source_refs=["evt_src"], version=1, updated_at=ctx.now(), labels=[Label(info_class="retired_label")])
    prior = ObjectCard(id="obj_prior", type="project", title="待查前身", body="旧",
        source_refs=["evt_src"], version=1, updated_at=ctx.now(), labels=[Label(info_class="chitchat")],
        superseded_by=target.id)
    ctx.store.objects.put(target)
    ctx.store.objects.put(prior)

    async def call(key, tool, args):
        return await ctx.tools.invoke(chat.id, ToolInvocation(dlv_id=delivery.id, tool_call_id=key,
            name=f"archive.{tool}", arguments=args))

    async def projections(key):
        read = await call(f"read-{key}", "read", {"id": prior.id})
        search = await call(f"search-{key}", "search", {"query": prior.title, "include_stale": True})
        assert read["item"] == search["items"][0]
        return read["item"]

    with pytest.raises(AgentError, match="可见等级"):
        await call("blocked-target", "read", {"id": target.id})
    assert "superseded_by" not in await projections("unregistered")

    ctx.store.rules.put(Rule(info_class="retired_label", min_level=4, scope="global"))
    assert (await projections("allowed"))["superseded_by"] == target.id
    ctx.store.rules.put(Rule(info_class="retired_label", min_level=4, scope="global", never=True))
    assert "superseded_by" not in await projections("revoked")
    with pytest.raises(AgentError, match="档案已变更"):
        await call("read-allowed", "read", {"id": prior.id})
    with pytest.raises(AgentError, match="档案搜索结果已变更"):
        await call("search-allowed", "search", {"query": prior.title, "include_stale": True})


async def test_clearing_judge_context_does_not_renew_stale_progress_card(ctx):
    node = ctx.nodes.director()
    now = ctx.now()
    old_event = Event(id=new_id("evt"), kind="message", dedup_key=new_id("evt"), bat_id=new_id("bat"),
                      occurred_at=now - timedelta(days=40), received_at=now)
    edit_event = Event(id=new_id("evt"), kind="message", dedup_key=new_id("evt"), bat_id=new_id("bat"),
                       occurred_at=now, received_at=now)
    ctx.store.events.put(old_event)
    ctx.store.events.put(edit_event)
    place = ctx.store.places.list()[0]
    card = ObjectCard(id="obj_recheck_brief", type="project_progress", title="设备状态简述", body="已下线",
                      source_refs=[old_event.id], updated_at=now, version=1,
                      judge_context={"summary": "设备已下线", "observed_at": old_event.occurred_at,
                                     "expires_at": now + timedelta(days=1), "person_ids": [],
                                     "place_keys": [place.place_key]})
    ctx.store.objects.put(card)
    before = ctx.archive.read_item(card.id, node.id).freshness
    assert before.age_days == 40 and before.stale is True

    await ctx.archive.write(ArchiveWriteArgs(kind="object", source_refs=[edit_event.id], data={
        "id": card.id, "judge_context": None,
    }), node.id, "system")
    after = ctx.archive.read_item(card.id, node.id).freshness
    assert after.as_of == before.as_of == old_event.occurred_at
    assert after.age_days == 40 and after.stale is True
    assert not (await ctx.archive.search(ArchiveSearchArgs(query="设备状态简述"), node.id)).items
