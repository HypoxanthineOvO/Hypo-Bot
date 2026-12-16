import asyncio
from datetime import timedelta

import pytest

from hypo_agent import knowledge
from hypo_agent.config.models import Channel
from hypo_agent.inbox.paired_places import save_paired_places
from hypo_agent.runtime.context_inject import confirm_context, load_snapshot, prepare_context
from hypo_agent.schema import (Content, Delivery, FileRef, KnowledgeEntry, KnowledgeEvidence,
                               Label, Place, RawEvent, Sender, new_id)
from hypo_agent.schema.base import READONLY_PRIVATE
from hypo_agent.store.timeline import event_place
from hypo_agent.switchboard.state import initial_tags


async def receive(ctx, text, at, *, place="sim_wechat_owner:teacher-direct", owner=False, kind="direct", sender=None):
    channel, room = place.split(":", 1)
    owner_view = channel.endswith("_owner")
    raw = RawEvent(dedup_key=f"{channel}:{new_id('evt')}", occurred_at=at,
        seen_from="owner" if owner_view else "assistant", from_self=owner_view and owner,
        place=Place(id=room, kind=kind, title="测试会话"),
        sender=Sender(account=sender or ("owner-wx" if owner else "teacher-wx"), display_name="测试发言人"),
        content=[Content(type="text", text=text)])
    event, = await ctx.inbox.accept(channel, [raw])
    return event


def delivery_for(node, event, *, place=None, tags=None):
    return Delivery(id=new_id("dlv"), trace_id=event.bat_id, node_id=node.id,
                    events=[event], expect="reply", reply_place=place or event_place(event), tags=tags)


def attach_label(ctx, event, label):
    ctx.store.files.put(FileRef(id=new_id("fil"), path="fixture.txt", name="fixture.txt", mime="text/plain",
                                size=0, origin=event.id, labels=[label]))


async def test_later_owner_replies_keep_history_labels_and_anchor_watermark(ctx):
    node = ctx.nodes.director()
    ref = "session-later-messages"
    base = ctx.now() - timedelta(minutes=1)
    history = await receive(ctx, "前文", base - timedelta(seconds=10))
    anchor = await receive(ctx, "明天几点上课？", base)
    queued = delivery_for(node, anchor)
    ctx.store.deliveries.put(queued)

    first = await receive(ctx, "下午两点。", base, owner=True)
    second = await receive(ctx, "地点我也发给你了。", base + timedelta(seconds=13), owner=True)
    private = await receive(ctx, "含私密附件", base + timedelta(seconds=14), owner=True)
    label = Label(info_class="teaching")
    attach_label(ctx, second, label)
    attach_label(ctx, private, Label(info_class=READONLY_PRIVATE))

    delivery = ctx.store.deliveries.require(queued.id)
    place = delivery.reply_place
    assert [row.evt_id for row in ctx.store.place_timeline_after(place, anchor=anchor, limit=1)] == [private.id]
    prepare_context(ctx, node, delivery, ref)
    ctx.store.deliveries.put(delivery)
    context = ctx.store.deliveries.require(delivery.id).context
    assert [message.evt_id for message in context.recent_messages] == [history.id]
    assert [(message.evt_id, message.role) for message in context.later_messages] == [
        (first.id, "owner"), (second.id, "owner"), (private.id, "owner")]
    assert context.later_messages[0].text == "下午两点。"
    assert context.later_messages[1].text.endswith("地点我也发给你了。")
    assert not context.later_messages[1].redacted
    assert context.later_messages[2].redacted
    assert ctx.store.get_delivery_labels(delivery.id) == [label]
    advances = load_snapshot(ctx.store, delivery.id)["advances"]
    assert advances[place] == {"at": anchor.occurred_at.isoformat(), "keys": [history.id, anchor.id]}
    confirm_context(ctx.store, delivery.id, ref)
    assert ctx.store.context_watermark(ref, place).at == anchor.occurred_at

    next_event = await receive(ctx, "收到，谢谢。", base + timedelta(seconds=30))
    following = delivery_for(node, next_event)
    prepare_context(ctx, node, following, ref)
    assert following.context.mode == "delta"
    assert [message.evt_id for message in following.context.recent_messages] == [first.id, second.id, private.id]
    assert not following.context.later_messages


@pytest.mark.parametrize("invalidation", ["expiry", "replacement", "private_evidence"])
async def test_retry_rechecks_cached_place_facts_without_rebuilding_context(ctx, invalidation):
    node = ctx.nodes.director()
    place = "sim_qq:polaris"
    ref = "same-session-place-facts"
    base = ctx.now() - timedelta(minutes=1)
    source = await receive(ctx, "主机故障消息", base, place=place, kind="group")
    support = await receive(ctx, "项目长期背景", base + timedelta(seconds=1), place=place, kind="group")
    anchor = await receive(ctx, "现在什么情况？", base + timedelta(seconds=5), place=place, kind="group")
    entry = KnowledgeEntry(id="kn_retry_status", key="fault", title="主机仍在排障", category="incident",
        place_key=place, status="confirmed", temporal_kind="ephemeral_state", as_of=source.occurred_at,
        expires_at=ctx.now() + timedelta(seconds=20), created_at=base, updated_at=base,
        decided_at=base + timedelta(seconds=2),
        evidence=[KnowledgeEvidence(evt_id=source.id, at=source.occurred_at, place_key=place)])
    stable = KnowledgeEntry(id="kn_retry_stable", key="background", title="项目长期背景", category="note",
        place_key=place, status="confirmed", temporal_kind="stable_fact", created_at=base, updated_at=base,
        decided_at=base + timedelta(seconds=2),
        evidence=[KnowledgeEvidence(evt_id=support.id, at=support.occurred_at, place_key=place)])
    knowledge.put(ctx, entry)
    knowledge.put(ctx, stable)
    delivery = delivery_for(node, anchor)
    prepare_context(ctx, node, delivery, ref)
    ctx.store.deliveries.put(delivery)
    snapshot = load_snapshot(ctx.store, delivery.id)
    assert len(delivery.context.place_facts) == 2

    if invalidation == "expiry":
        ctx.clock_offset_s += 30
    elif invalidation == "replacement":
        entry.superseded_by = stable.id
        knowledge.put(ctx, entry)
    else:
        attach_label(ctx, source, Label(info_class=READONLY_PRIVATE))

    retry = ctx.store.deliveries.require(delivery.id)
    prepare_context(ctx, node, retry, ref)
    assert retry.context.place_facts == [stable.title]
    assert retry.context.model_dump(exclude={"place_facts"}) == delivery.context.model_dump(exclude={"place_facts"})
    assert load_snapshot(ctx.store, retry.id) == snapshot


async def test_later_paired_messages_deduplicate_and_keep_newest_rows(ctx):
    for channel, view in (("qq", "assistant"), ("qq_owner", "owner")):
        ctx.config.current.channels.channels.append(Channel(id=channel, kind="simulated",
            endpoint=f"http://adapter/{channel}", token="fixture", seen_from=view, self_account=f"{view}-qq"))
    assistant, mirror = "qq:bot-room", "qq_owner:group:room"
    save_paired_places(ctx.store, assistant, mirror)
    ctx.config.current.runtime.context_delta_max_messages = 2
    node = ctx.nodes.director()
    base = ctx.now() - timedelta(minutes=1)

    async def at(offset, place, text):
        return await receive(ctx, text, base + timedelta(seconds=offset), place=place, kind="group")

    anchor = await at(0, assistant, "现在怎样了？")
    await at(1, mirror, "正在查。")
    update = await at(2, assistant, "已经定位到问题。")
    await at(3, mirror, "已经定位到问题。")
    resolution = await at(4, mirror, "修复已验证。")
    delivery = delivery_for(node, anchor)
    prepare_context(ctx, node, delivery, "session-paired-later")
    assert [message.evt_id for message in delivery.context.later_messages] == [update.id, resolution.id]
    assert not delivery.context.recent_messages
    assert "context" in delivery.model_dump()


async def test_owner_direct_overtakes_passive_queue_after_in_flight_delivery(ctx, monkeypatch):
    node = ctx.nodes.director()
    base = ctx.now()
    request = await receive(ctx, "查一下课表", base, place="sim_wechat:other-owner-direct", owner=True)
    first = delivery_for(node, request, tags=initial_tags(ctx, request))
    passive = []
    for number in (1, 2):
        event = await receive(ctx, f"镜像消息 {number}", base + timedelta(seconds=number))
        passive.append(delivery_for(node, event))
    request = await receive(ctx, "先帮我看这条", base + timedelta(seconds=3),
                            place="sim_wechat:owner-direct", owner=True)
    interactive = delivery_for(node, request, tags=initial_tags(ctx, request))
    assert interactive.tags.from_owner and interactive.tags.to_assistant

    submitted = []
    started, release = asyncio.Event(), asyncio.Event()
    original = ctx.runtime.backend.submit

    async def submit(ref, delivery):
        submitted.append(delivery.id)
        if delivery.id == first.id:
            started.set()
            await release.wait()
        return await original(ref, delivery)

    monkeypatch.setattr(ctx.runtime.backend, "submit", submit)
    monkeypatch.setattr(ctx.runtime.backend, "script", lambda node, delivery: [])
    await ctx.runtime.deliver(first)
    worker = ctx.runtime.workers[node.id]
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        for delivery in (*passive, interactive):
            await ctx.runtime.deliver(delivery)
        assert submitted == [first.id]
    finally:
        release.set()
        await asyncio.wait_for(worker, timeout=3)
    assert submitted == [first.id, interactive.id, *(delivery.id for delivery in passive)]
    assert all(ctx.store.deliveries.require(id).last_error.message == "no_reply_anomaly" for id in submitted)


async def test_paired_history_preserves_owner_identity_and_owner_only_file(ctx):
    assistant, mirror = "sim_wechat:pair@chatroom", "sim_wechat_owner:pair@chatroom"
    save_paired_places(ctx.store, assistant, mirror)
    node = ctx.nodes.director()
    base = ctx.now() - timedelta(minutes=1)
    question = await receive(ctx, "照片拍好了吗？", base, place=assistant, kind="group")
    anchor = delivery_for(node, question)
    bot_copy = await receive(ctx, "拍好了，请看。", base + timedelta(seconds=3), place=assistant, kind="group",
                             sender="fixture-unregistered")
    root = ctx.store.path / "files" / "sim_wechat_owner"
    root.mkdir()
    (root / "fixture.png").write_bytes(b"fixture-image")
    raw = RawEvent(dedup_key="sim_wechat_owner:paired-reply", occurred_at=base + timedelta(seconds=4),
        seen_from="owner", from_self=True, place=Place(id="pair@chatroom", kind="group", title="测试会话"),
        sender=Sender(account="owner-private-view", display_name="测试发言人"), content=[
            {"type": "text", "text": "拍好了，请看。"},
            {"type": "image", "path": "sim_wechat_owner/fixture.png", "name": "fixture.png"},
        ])
    owner_copy, = await ctx.inbox.accept("sim_wechat_owner", [raw])
    ref, = ctx.store.files.list(origin=owner_copy.id)
    prepare_context(ctx, node, anchor, "paired-identity-session")
    merged, = anchor.context.later_messages
    assert merged.role == "owner" and merged.evt_id == bot_copy.id
    assert owner_copy.id in merged.source_refs and ref.id in merged.text


async def test_pre_saved_delivery_records_enqueue_time_at_deliver(ctx, monkeypatch):
    from hypo_agent.runtime.journal import queue_time

    node = ctx.nodes.director()
    first = delivery_for(node, await receive(ctx, "先占位", ctx.now()))
    entered, release = asyncio.Event(), asyncio.Event()
    original_submit = ctx.runtime.backend.submit

    async def hold_first(ref, delivery):
        if delivery.id == first.id:
            entered.set()
            await release.wait()
        return await original_submit(ref, delivery)

    monkeypatch.setattr(ctx.runtime.backend, "submit", hold_first)
    monkeypatch.setattr(ctx.runtime.backend, "script", lambda node, delivery: [])
    now_value = [ctx.now()]
    monkeypatch.setattr(ctx, "now", lambda: now_value[0])
    await ctx.runtime.deliver(first)
    await asyncio.wait_for(entered.wait(), timeout=2)
    t0 = ctx.now()
    now_value[0] = t0 + timedelta(seconds=10)
    second = delivery_for(node, await receive(ctx, "等待排队计时", now_value[0]))
    ctx.store.deliveries.put(second)
    await ctx.runtime.deliver(second)
    recorded = queue_time(ctx, second)
    assert recorded == now_value[0]
    release.set()
    await asyncio.wait_for(ctx.runtime.workers[node.id], timeout=3)
