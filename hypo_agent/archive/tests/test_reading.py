import pytest
from hypo_agent.schema import (AgentError, ArchiveReadArgs, ArchiveSearchArgs,
    ArchiveWriteArgs, Event, Label, NodeCard, ObjectCard, Place, PlaceCard, Quote, Rule, StateRef, ToolInvocation, new_id)


@pytest.mark.asyncio
async def test_all_archive_kinds_are_readable(ctx):
    node = ctx.nodes.director()
    quote = Quote(id=new_id("qt"), speaker=ctx.owner().id, text="测试原话",
        event_id="evt_source", at=ctx.now(), attached_to=[node.id])
    ctx.store.quotes.put(quote)
    ctx.store.state_refs.put(StateRef(id="state-lessons", title="课表查询入口",
                                     capability_id="booking.lessons.list", args={}))
    result = await ctx.archive.search(ArchiveSearchArgs(query="", limit=100), node.id)
    assert {item.kind for item in result.items} == {"object", "quote", "guide", "person", "node", "state_ref"}
    for item in result.items:
        read = await ctx.archive.read(ArchiveReadArgs(id=item.id), node.id)
        assert read.item == item
    quote_item = next(item for item in result.items if item.id == quote.id)
    assert quote_item.labels == node.base_labels


@pytest.mark.asyncio
async def test_chat_at_rule_level_can_read_but_unlabelled_is_private(ctx):
    place = ctx.store.places.list()[0]
    place.audience_level = 2
    ctx.store.places.put(place)
    node = NodeCard(id=new_id("nd"), name="项目发言人", kind="chat", scope="只读测试",
                    places=[place.place_key])
    ctx.store.nodes.put(node)
    card = ObjectCard(id=new_id("obj"), type="project", title="稳定项目背景", body="不含当前进展",
        labels=[Label(info_class="project_progress")], source_refs=["evt_source"],
        version=1, updated_at=ctx.now())
    ctx.store.objects.put(card)
    assert (await ctx.archive.read(ArchiveReadArgs(id=card.id), node.id)).item.labels == card.labels
    with pytest.raises(AgentError, match="可见等级"):
        await ctx.archive.read(ArchiveReadArgs(id=ctx.owner().id), node.id)
    node.places.append("unregistered:place")
    ctx.store.nodes.put(node)
    with pytest.raises(AgentError, match="可见等级"):
        await ctx.archive.read(ArchiveReadArgs(id=card.id), node.id)


@pytest.mark.asyncio
async def test_blank_sources_and_unknown_nodes_rejected(ctx):
    args = ArchiveWriteArgs(kind="object", source_refs=[""], data={})
    with pytest.raises(AgentError, match="注明"):
        await ctx.archive.write(args, ctx.nodes.director().id, "system")
    with pytest.raises(AgentError, match="没有登记"):
        await ctx.archive.search(ArchiveSearchArgs(query=""), "nd_missing")


@pytest.mark.asyncio
async def test_archive_search_all_words_is_optional_and_still_respects_visibility(ctx):
    public, private = [ObjectCard(id=new_id('obj'), type='project', title='GPU 模拟器', body='校准阶段',
        labels=[Label(info_class=label)], source_refs=['evt_source'], version=1, updated_at=ctx.now())
        for label in ('chitchat', 'money')]
    ctx.store.objects.put(public)
    ctx.store.objects.put(private)
    place = ctx.store.places.list()[0]
    place.audience_level = 0
    ctx.store.places.put(place)
    chat = NodeCard(id=new_id('nd'), name='测试发言人', kind='chat', scope='只读', places=[place.place_key])
    ctx.store.nodes.put(chat)

    async def ids(query):
        result = await ctx.archive.search(ArchiveSearchArgs(query=query, kinds=['object']), chat.id)
        return {item.id for item in result.items}

    assert not ctx.config.current.runtime.archive_search_all_words
    assert public.id not in await ids('gpu 校准')
    assert public.id in await ids('gpu 模拟器')
    ctx.config.current.runtime.archive_search_all_words = True
    assert (await ids('  校准\tGpU ')) == {public.id}
    assert public.id not in await ids('gpu 不存在')
    assert not await ids('  ')


@pytest.mark.asyncio
async def test_archive_scope_filters_use_exact_links_and_return_sources(ctx):
    node = ctx.nodes.director()
    event = Event(id=new_id('evt'), kind='message', dedup_key='scope-test',
        occurred_at=ctx.now(), received_at=ctx.now(), bat_id=new_id('bat'),
        channel_id='test', place=Place(id='research', title='课题组', kind='group'))
    ctx.store.events.put(event)
    card = ObjectCard(id=new_id('obj'), type='project', title='GPU 模拟器', body='稳定校准约定',
        source_refs=[event.id], version=1, updated_at=ctx.now())
    quote = Quote(id=new_id('qt'), speaker=ctx.owner().id, text='GPU 的校准约定',
        event_id=event.id, at=ctx.now(), attached_to=[card.id])
    ctx.store.objects.put(card)
    ctx.store.quotes.put(quote)
    ctx.store.quotes.put(quote.model_copy(update={'id': new_id('qt'), 'attached_to': [card.id + '-other']}))

    async def search(**args):
        return (await ctx.archive.search(ArchiveSearchArgs(all_words=True, **args), node.id)).items

    grouped = await search(query='校准\tGPU', object_id=card.id, place_key='test:research', kinds=['object', 'quote'])
    assert {item.id: item.source_refs for item in grouped} == {card.id: [event.id], quote.id: [event.id]}
    matched = await search(query='校准 GPU', object_id=card.id, person_id=quote.speaker, place_key='test:research')
    assert [item.id for item in matched] == [quote.id]
    assert not await search(query='校准 不存在', object_id=card.id)
    assert not await search(query='校准 GPU', object_id=card.id, person_id='ps_missing')
    assert not await search(query='校准 GPU', object_id=card.id, place_key='test:other')


async def test_archive_search_crosses_the_former_candidate_limit(ctx, active_delivery, monkeypatch):
    node, delivery = active_delivery
    ctx.store.rules.put(Rule(info_class="archive_limit_public", min_level=0, scope="global"))
    first = ObjectCard(id="obj_limit_noise", type="project", title="其他档案", body="背景",
                       labels=[Label(info_class="archive_limit_public")], source_refs=["evt_limit"], version=1,
                       updated_at=ctx.now())
    count, = ctx.store.db.execute("SELECT count(*) FROM objects").fetchone()
    rows = ((f"obj_limit_{ordinal}", first.model_copy(update={
        "id": f"obj_limit_{ordinal}", "title": "Straße 末尾" if ordinal >= 9999 else first.title,
        "labels": first.labels if ordinal == 10001 else [Label(info_class="undefined_limit_test")],
    }).model_dump_json()) for ordinal in range(count + 1, 10002))
    with ctx.store.transaction():
        ctx.store.db.executemany("INSERT INTO objects(id,data) VALUES(?,?)", rows)
    args = ArchiveSearchArgs(query="STRASSE 末尾", kinds=["object"], all_words=True, limit=3)
    expected = ["obj_limit_9999", "obj_limit_10000", "obj_limit_10001"]
    assert [item.id for item in (await ctx.archive.search(args, node.id)).items] == expected

    phases = []
    search = ctx.archive.search

    async def observe(*args, **kwargs):
        phases.append(ctx.store.db.in_transaction)
        return await search(*args, **kwargs)

    monkeypatch.setattr(ctx.archive, "search", observe)
    result = await ctx.tools.invoke(node.id, ToolInvocation(
        dlv_id=delivery.id, tool_call_id="archive-limit", name="archive.search",
        arguments=args.model_dump(mode="json"),
    ))
    assert [item["id"] for item in result["items"]] == expected
    assert phases == [False]

    chat = NodeCard(id="nd_limit_chat", name="档案测试", kind="chat", scope="档案查询", places=["test:archive"])
    ctx.store.nodes.put(chat)
    ctx.store.places.put(PlaceCard(place_key="test:archive", title="档案", kind="group", audience_level=4))
    chat_delivery = delivery.model_copy(update={"id": new_id("dlv"), "node_id": chat.id, "reply_place": "test:archive"})
    ctx.store.deliveries.put(chat_delivery)
    limited = args.model_copy(update={"limit": 1})
    result = await ctx.tools.invoke(chat.id, ToolInvocation(
        dlv_id=chat_delivery.id, tool_call_id="archive-limit-chat", name="archive.search",
        arguments=limited.model_dump(mode="json"),
    ))
    assert [item["id"] for item in result["items"]] == ["obj_limit_10001"]


@pytest.mark.asyncio
async def test_archive_search_offloads_off_event_loop_and_stops_at_limit(ctx, monkeypatch):
    import asyncio
    import threading

    node = ctx.nodes.director()
    base_at = ctx.now()
    for idx in range(5):
        ctx.store.quotes.put(Quote(
            id=f"qt_fast_{idx}", speaker=ctx.owner().id, text=f"异步检索原话 {idx}",
            event_id=f"evt_{idx}", at=base_at, attached_to=[node.id],
        ))
    observed = []
    decode = Quote.model_validate_json
    main_thread = threading.get_ident()

    def track_decode(raw):
        observed.append(threading.get_ident())
        return decode(raw)

    monkeypatch.setattr(Quote, "model_validate_json", track_decode)
    result = await ctx.archive.search(ArchiveSearchArgs(query="异步检索原话", kinds=["quote"], limit=1), node.id)
    assert len(result.items) == 1
    assert len(observed) < 5 and observed and all(tid != main_thread for tid in observed)


@pytest.mark.asyncio
async def test_archive_search_corrections_preserve_microseconds_and_parse_once_when_filtered(ctx, monkeypatch):
    from datetime import timedelta

    node = ctx.nodes.director()
    base_at = ctx.now().replace(microsecond=0)
    old_qt = Quote(id="qt_micro_old_filtered", speaker=ctx.owner().id, text="微秒排序同秒",
                   event_id="evt_mo", at=base_at + timedelta(microseconds=100), attached_to=[node.id])
    new_qt = Quote(id="qt_micro_new_visible", speaker=ctx.owner().id, text="微秒排序同秒",
                   event_id="evt_mn", at=base_at + timedelta(microseconds=300), attached_to=[node.id])
    # Insert newer first, older later in rowid order, then mark both as corrections.
    for idx, q in enumerate((new_qt, old_qt)):
        base_old = Quote(id=f"qt_base_{idx}", speaker=ctx.owner().id, text="旧文本",
                         event_id=f"evt_b_{idx}", at=base_at - timedelta(seconds=10), attached_to=[node.id])
        ctx.store.quotes.put(base_old)
        ctx.store.quotes.put(q)
        ctx.store.db.executemany("INSERT INTO meta(key,value) VALUES(?,?)", [
            (f"archive_correction:next:{base_old.id}", q.id),
            (f"archive_correction:previous:{q.id}", base_old.id),
        ])

    calls = 0
    decode = Quote.model_validate_json

    def count_decode(raw):
        nonlocal calls
        calls += 1
        return decode(raw)

    monkeypatch.setattr(Quote, "model_validate_json", count_decode)
    res = await ctx.archive.search(
        ArchiveSearchArgs(query="微秒排序同秒", kinds=["quote"], limit=1),
        node.id, allow_item=lambda item: item.id != old_qt.id,
    )
    assert [item.id for item in res.items] == [new_qt.id]

    # When many corrections are filtered by allow_item, none should be decoded more than once.
    calls = 0
    for idx in range(60):
        base_q = Quote(id=f"qt_bulk_base_{idx}", speaker=ctx.owner().id, text="旧批量",
                       event_id=f"evt_bb_{idx}", at=base_at - timedelta(minutes=5), attached_to=[node.id])
        corr_q = Quote(id=f"qt_bulk_{idx:03d}", speaker=ctx.owner().id, text="单次解析批量",
                       event_id=f"evt_bc_{idx}", at=base_at + timedelta(seconds=idx + 1), attached_to=[node.id])
        ctx.store.quotes.put(base_q)
        ctx.store.quotes.put(corr_q)
        ctx.store.db.executemany("INSERT INTO meta(key,value) VALUES(?,?)", [
            (f"archive_correction:next:{base_q.id}", corr_q.id),
            (f"archive_correction:previous:{corr_q.id}", base_q.id),
        ])
    calls = 0
    filtered = await ctx.archive.search(
        ArchiveSearchArgs(query="单次解析批量", kinds=["quote"], limit=1),
        node.id, allow_item=lambda item: item.id == "qt_bulk_000",
    )
    assert [item.id for item in filtered.items] == ["qt_bulk_000"]
    assert calls < 75
