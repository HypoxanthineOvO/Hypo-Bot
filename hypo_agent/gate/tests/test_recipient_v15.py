import pytest
from unittest.mock import AsyncMock
from hypo_agent.schema import *


@pytest.fixture
def group_context(sent):
    node = next(node for node in sent.store.nodes.list() if "GPU" in node.name)
    node.base_labels, node.seen_labels = [], []
    node.places = ["sim_qq:project-group"]
    sent.store.nodes.put(node)
    place = sent.store.places.require("sim_qq:project-group")
    place.audience_level = 2
    sent.store.places.put(place)
    return sent, node


def delivery(ctx, node, *, person=None, kind="message", place="sim_qq:project-group"):
    trace = new_id("bat")
    channel, place_id = place.split(":", 1)
    event = Event(id=new_id("evt"), kind=kind, dedup_key=new_id("evt"), occurred_at=ctx.now(),
        received_at=ctx.now(), bat_id=trace, channel_id=channel,
        place=Place(id=place_id, kind="group", title="来源场所") if kind == "message" else None)
    item = Delivery(id=new_id("dlv"), trace_id=trace, node_id=node.id, events=[event],
        expect="reply" if kind == "message" else "task", reply_place=place, status="finished",
        person=DeliveryPerson(person_id=person.id, name=person.name, level=person.global_level) if person else None)
    ctx.store.deliveries.put(item)
    return item


def request(node, item, *, info_class="project_file", target="sim_qq:project-group", label_node=None):
    return SendRequest(id=new_id("snd"), trace_id=item.trace_id, dlv_id=item.id, from_node=node.id,
        kind="say", target=PlaceTarget(place=target), content=[SendContent(type="text", text="项目答复")],
        content_hash="reply", extra_labels=[Label(info_class=info_class, node_id=label_node or node.id)])


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [True, False])
async def test_console_owner_instruction_to_direct_peer_uses_peer_not_owner_level(group_context, confirmed):
    ctx, node = group_context
    peer = Person(id=new_id("ps"), name="不在项目里的人", global_level=4, confirmed_by_owner=confirmed)
    ctx.store.persons.put(peer)
    target = "sim_qq:outside-direct"
    ctx.store.places.put(PlaceCard(place_key=target, title="对方的私聊", kind="direct",
        peer_person_id=peer.id, audience_level=4))
    origin = delivery(ctx, node, person=ctx.owner(), place="console:owner")
    outgoing = request(node, origin, target=target)
    file = FileRef(id=new_id("fil"), path="project.txt", name="项目文件", mime="text/plain", size=1,
        labels=outgoing.extra_labels, origin="test")
    ctx.store.files.put(file)
    outgoing.kind, outgoing.content = "file", [SendContent(type="file", file_id=file.id)]
    assert (await ctx.gate.submit(outgoing)).status == "waiting_ask"


@pytest.mark.asyncio
@pytest.mark.parametrize("info_class,status", [("project_file", "waiting_ask"), ("schedule", "sent")])
async def test_node_scope_group_must_belong_to_label_node_but_global_scope_need_not(group_context, info_class, status):
    ctx, node = group_context
    place = ctx.store.places.require("sim_qq:project-group")
    place.audience_level = 4
    ctx.store.places.put(place)
    other = node.model_copy(update={"id": new_id("nd"), "name": "另一项目", "places": []})
    ctx.store.nodes.put(other)
    origin = delivery(ctx, node, person=ctx.owner())
    assert (await ctx.gate.submit(request(node, origin, info_class=info_class, label_node=other.id))).status == status


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,place", [("timer", "sim_qq:project-group"),
    ("task_report", "sim_qq:project-group"), ("message", "sim_qq:elsewhere")])
async def test_timer_task_report_or_elsewhere_instruction_uses_only_target_group_level(group_context, kind, place):
    ctx, node = group_context
    origin = delivery(ctx, node, kind=kind, place=place)
    assert (await ctx.gate.submit(request(node, origin))).status == "sent"


@pytest.mark.asyncio
async def test_same_group_message_still_limits_unidentified_speaker(group_context):
    ctx, node = group_context
    origin = delivery(ctx, node)
    assert (await ctx.gate.submit(request(node, origin))).status == "waiting_ask"


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True])
async def test_approved_capability_note_keeps_origin_speaker_and_can_reply_without_another_ask(group_context, nested):
    ctx, node = group_context
    junior = next(person for person in ctx.store.persons.list() if person.name == "学弟小王")
    origin = delivery(ctx, node, person=junior)
    cap = next(cap for cap in ctx.capability.list() if cap.id == "project.sessions.recent")
    cap.gate = "ask"
    ctx.runtime.deliver = AsyncMock(side_effect=lambda item: item)
    call = await ctx.capability.call(CapCall(id=new_id("cap"), trace_id=origin.trace_id,
        dlv_id=origin.id, from_node=node.id, capability_id=cap.id, args={}, status="received"))
    ask = ctx.gate.blocking_ask("cap_id", call.id)
    await ctx.gate.answer(ask.id, "同意", None, "console")
    note = ctx.store.deliveries.require("dlv_note_" + ask.id)
    assert note.origin_dlv_id == origin.id and note.person == origin.person
    assert note.reply_place == origin.reply_place
    if nested:
        note = note.model_copy(update={"id": new_id("dlv"), "origin_dlv_id": note.id})
        ctx.store.deliveries.put(note)
    result = await ctx.gate.submit(request(node, note, info_class="project_progress"))
    assert result.status == "sent" and len(ctx.store.asks.list()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["missing", "dangling", "cycle"])
async def test_note_without_a_valid_origin_never_expands_group_reply_scope(group_context, broken):
    ctx, node = group_context
    note = Delivery(id=new_id("dlv"), trace_id="system", node_id=node.id, events=[], expect="note")
    if broken == "dangling":
        note.origin_dlv_id = new_id("dlv")
    elif broken == "cycle":
        note.origin_dlv_id = note.id
    ctx.store.deliveries.put(note)
    assert (await ctx.gate.submit(request(node, note))).status == "waiting_ask"


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed,audience,status", [(True, 2, "sent"), (False, 4, "waiting_ask"),
    (True, 0, "waiting_ask")])
async def test_direct_peer_requires_confirmed_node_relation_and_place_level(group_context, confirmed, audience, status):
    ctx, node = group_context
    peer = Person(id=new_id("ps"), name="项目同学", confirmed_by_owner=confirmed,
        relations=[Relation(node_id=node.id, level=2)])
    ctx.store.persons.put(peer)
    ctx.store.places.put(PlaceCard(place_key="sim_qq:peer-direct", title="项目同学的私聊",
        kind="direct", peer_person_id=peer.id, audience_level=audience))
    origin = delivery(ctx, node, person=ctx.owner(), place="console:owner")
    assert (await ctx.gate.submit(request(node, origin, target="sim_qq:peer-direct"))).status == status


@pytest.mark.asyncio
@pytest.mark.parametrize("bound,status", [(True, "sent"), (False, "waiting_ask")])
async def test_core_notification_without_message_delivery_uses_only_bound_group_level(group_context, bound, status):
    ctx, node = group_context
    if not bound:
        node.places = []
        ctx.store.nodes.put(node)
    outgoing = SendRequest(id=new_id("snd"), trace_id="system", from_node="core", kind="say",
        target=PlaceTarget(place="sim_qq:project-group"), content=[SendContent(type="text", text="定时项目进展")],
        extra_labels=[Label(info_class="project_progress", node_id=node.id)], content_hash="scheduled")
    assert (await ctx.gate.submit(outgoing)).status == status
