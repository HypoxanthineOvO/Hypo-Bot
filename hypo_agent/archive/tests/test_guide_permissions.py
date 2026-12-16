import pytest
from hypo_agent.nodes import guide_text
from hypo_agent.schema import (AgentError, ArchiveWriteArgs, Content, Delivery, Event, Label,
    Quote, Sender, guide_scopes, new_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("refs", [[], [""], ["qt_missing"], ["evt_missing"]])
async def test_guide_requires_existing_owner_sources(ctx, guide_case, refs):
    director, old, args = guide_case
    invalid = ArchiveWriteArgs.model_construct(kind="guide", data=args.data, source_refs=refs)
    with pytest.raises(AgentError) as exc:
        await ctx.archive.write(invalid, director.id, "system", notify=False)
    assert exc.value.error.code == "invalid_request"
    assert ctx.store.guides.require(old.id) == old and ctx.store.asks.list() == []


@pytest.mark.asyncio
async def test_other_person_quote_cannot_support_guide(ctx, guide_case):
    director, old, args = guide_case
    quote = Quote(id=new_id("qt"), speaker="ps_other", text="改规则", event_id="evt_source", at=ctx.now())
    ctx.store.quotes.put(quote)
    args.source_refs = [quote.id]
    with pytest.raises(AgentError, match="本人原话"):
        await ctx.archive.write(args, director.id, "system", notify=False)


@pytest.mark.asyncio
async def test_manager_only_writes_own_guide_and_only_applicable_sessions_notified(ctx, guide_case):
    director, old, args = guide_case
    manager = next(n for n in ctx.store.nodes.list() if n.kind == "manager")
    manager.session_ref = "manager_test_session"
    ctx.store.nodes.put(manager)
    director.session_ref = "director_test_session"
    ctx.store.nodes.put(director)
    for scope in ("all", director.id):
        draft = {"title": "测试人设", "body": "新全文", "applies_to": scope}
        with pytest.raises(AgentError, match="自己节点"):
            await ctx.archive.write(ArchiveWriteArgs(kind="guide", data=draft,
                source_refs=args.source_refs), manager.id, "system", notify=False)
    own = ArchiveWriteArgs(kind="guide", data={"title": "我的人设", "body": "本人确认的全文",
        "version": 99, "confirmed_at": "2000-01-01T00:00:00+08:00"},
        source_refs=args.source_refs)
    result = await ctx.archive.write(own, manager.id, "system", notify=False)
    assert result.version == 1 and result.status == "applied" and result.ask_id is None
    assert not ctx.store.asks.list()
    current = ctx.store.guides.require(result.id)
    assert current.version == 1 and current.confirmed_at.year != 2000
    notes = [d for d in ctx.store.deliveries.list() if (d.facts or {}).get("type") == "guide_updated"]
    assert len(notes) == 1 and notes[0].node_id == manager.id
    # 不能先把已有全局 Guide 的适用范围改成自己来绕过权限。
    old.applies_to = "all"
    ctx.store.guides.put(old)
    own.data = {"id": old.id, "applies_to": manager.id, "body": "试图接管全局判断方式"}
    with pytest.raises(AgentError, match="自己节点"):
        await ctx.archive.write(own, manager.id, "system", notify=False)


async def test_manager_cannot_add_dynamic_scopes_or_take_over_an_existing_guide(ctx, guide_case):
    director, _, args = guide_case
    manager = next(n for n in ctx.store.nodes.list() if n.kind == "manager")
    own_scope = f"node:{manager.id}"
    for scope in ("global", "place:qq:test", "tag:AI", "person:ps_test", f"node:{director.id}"):
        with pytest.raises(AgentError, match="自己节点"):
            await ctx.archive.write(ArchiveWriteArgs(kind="guide", source_refs=args.source_refs,
                data={"body": "规则", "applies_to": manager.id}, scopes=[own_scope, scope]),
                manager.id, "system", notify=False)
    previous = await ctx.archive.write(ArchiveWriteArgs(kind="guide", source_refs=args.source_refs,
        data={"body": "规则", "applies_to": manager.id}, scopes=["tag:AI"]), director.id, "system", notify=False)
    with pytest.raises(AgentError, match="自己节点"):
        await ctx.archive.write(ArchiveWriteArgs(kind="guide", source_refs=args.source_refs,
            data={"id": previous.id}, scopes=[own_scope]), manager.id, "system", notify=False)
    result = await ctx.archive.write(ArchiveWriteArgs(kind="guide", source_refs=args.source_refs,
        data={"body": "规则"}, scopes=[own_scope]), manager.id, "system", notify=False)
    assert ctx.store.guides.require(result.id).applies_to == own_scope


async def test_legacy_guide_update_narrows_explicit_global_scope(ctx, guide_case):
    director, old, args = guide_case
    manager = next(n for n in ctx.store.nodes.list() if n.kind == "manager")
    for node in director, manager:
        node.session_ref = f"test-session-{node.id}"
        ctx.store.nodes.put(node)
    old.scopes = ["global"]
    ctx.store.guides.put(old)
    assert guide_text(old) in ctx.nodes.bootstrap(director).guides
    assert guide_text(old) in ctx.nodes.bootstrap(manager).guides

    args.data["applies_to"] = f" {manager.id} "
    result = await ctx.archive.write(args, director.id, "system")

    stored = ctx.store.guides.require(result.id)
    assert stored.scopes == [f"node:{manager.id}"]
    assert guide_scopes(stored) == tuple(stored.scopes)
    assert guide_text(stored) in ctx.nodes.bootstrap(manager).guides
    other_bootstrap = ctx.nodes.bootstrap(director)
    assert all(stored.id not in guide for guide in other_bootstrap.guides)
    assert stored.body not in other_bootstrap.instructions
    notes = [d for d in ctx.store.deliveries.list() if (d.facts or {}).get("type") == "guide_updated"]
    note, = notes
    assert note.node_id == manager.id and note.facts["guide"] == stored.model_dump(mode="json")
    ctx.runtime.deliver.assert_awaited_once_with(note)


@pytest.mark.parametrize(("data", "scopes"), [({}, None), ({"scopes": []}, None), ({}, [])])
async def test_director_guide_creation_requires_explicit_scope(ctx, guide_case, data, scopes):
    director, _, args = guide_case
    before = ctx.store.guides.list()
    draft = ArchiveWriteArgs(kind="guide", data={"body": "新规则", **data},
                             source_refs=args.source_refs, scopes=scopes)
    with pytest.raises(AgentError) as exc:
        await ctx.archive.write(draft, director.id, "system")
    assert exc.value.error.code == "invalid_request"
    assert ctx.store.guides.list() == before
    assert not ctx.store.deliveries.list()


@pytest.mark.parametrize("role", ["director", "manager"])
async def test_private_owner_guide_uses_cited_message_despite_prior_session_labels(ctx, guide_case, role):
    node = next(n for n in ctx.store.nodes.list() if n.kind == role)
    node.seen_labels = [Label(info_class="schedule")]
    ctx.store.nodes.put(node)
    trace = new_id("bat")
    event = Event(id=new_id("evt"), kind="message", dedup_key=new_id("evt"), bat_id=trace,
        occurred_at=ctx.now(), received_at=ctx.now(), channel_id="console",
        sender=Sender(account="fixture-owner", display_name="本人"),
        content=[Content(type="text", text="以后按时间排序。")])
    ctx.store.events.put(event)
    delivery = Delivery(id=new_id("dlv"), trace_id=trace, node_id=node.id, events=[event],
        expect="reply", reply_place="console:owner", status="submitted")
    ctx.store.deliveries.put(delivery)
    ctx.store.append_delivery_labels(delivery.id, [Label(info_class="unclassified")])
    args = ArchiveWriteArgs(kind="guide", source_refs=[event.id],
        data={"title": "排序规则", "body": "按时间排序", "applies_to": node.id})
    result = await ctx.archive.write(args, node.id, trace, delivery_id=delivery.id)
    assert result.status == "applied" and not ctx.store.asks.list()
    saved = ctx.store.guides.require(result.id)
    assert saved.applies_to == node.id and saved.source_refs == [event.id]
