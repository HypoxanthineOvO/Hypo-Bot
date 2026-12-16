import pytest
from unittest.mock import AsyncMock
from hypo_agent.schema import *


@pytest.fixture
def make_send(sent):
    ctx = sent
    node = next(n for n in ctx.store.nodes.list() if n.kind == "manager" and "GPU" in n.name)
    node.base_labels, node.seen_labels = [], []
    ctx.store.nodes.put(node)
    junior = next(p for p in ctx.store.persons.list() if p.name == "学弟小王")

    def make(labels=(), target=None, person=junior, **kwargs):
        delivery = Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=node.id,
            events=[], expect="reply", reply_place="sim_qq:project-group",
            person=DeliveryPerson(person_id=person.id, name=person.name, level=person.global_level) if person else None)
        delivery.events = [Event(id=new_id("evt"), kind="message", dedup_key=new_id("evt"),
            occurred_at=ctx.now(), received_at=ctx.now(), bat_id=delivery.trace_id,
            channel_id="sim_qq", place=Place(id="project-group", kind="group", title="项目群"))]
        ctx.store.deliveries.put(delivery)
        return SendRequest(id=new_id("snd"), trace_id=delivery.trace_id, dlv_id=delivery.id,
            from_node=node.id, kind="say", target=target or PlaceTarget(place="sim_qq:project-group"),
            content=[SendContent(type="text", text="测试答复")], content_hash="content",
            extra_labels=[Label(info_class=c, node_id=node.id) for c in labels], **kwargs)
    return make


@pytest.mark.asyncio
@pytest.mark.parametrize("labels,status,decision", [
    ([], "sent", "allow"), (["project_progress"], "sent", "allow"),
    (["project_file"], "sent", "allow"), (["money"], "blocked", "block"),
    (["unclassified"], "waiting_ask", "ask_owner"), (["unknown_kind"], "waiting_ask", "ask_owner")])
async def test_rules_per_label(sent, make_send, labels, status, decision):
    result = await sent.gate.submit(make_send(labels))
    assert (result.status, result.verdict.decision) == (status, decision)
    assert bool(sent.store.asks.list()) == (decision == "ask_owner")


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [OwnerTarget(owner_tier="info"), PlaceTarget(place="console:owner"),
    PlaceTarget(place="sim_wechat:owner-direct"), PersonTarget(person_id="ps_00000000000000000000000001")])
async def test_owner_bypasses_never(sent, make_send, target):
    result = await sent.gate.submit(make_send(["money"], target=target))
    assert result.status == "sent"


@pytest.mark.asyncio
async def test_owner_readonly_private_chat_not_owner_place(sent, make_send):
    request = make_send(["money"], target=PlaceTarget(place="sim_wechat_owner:teacher-direct"))
    assert (await sent.gate.submit(request)).status == "blocked"


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [False, True])
async def test_owner_readonly_channel_blocks_ordinary_say_at_gate(sent, make_send, dry_run):
    sent.config.current.gate.dry_run = dry_run
    request = make_send(["project_progress"], target=PlaceTarget(place="sim_wechat_owner:teacher-direct"))
    result = await sent.gate.submit(request)
    assert result.status == "blocked"
    assert result.verdict.decision == "block"
    assert "只读账号" in result.verdict.reason
    assert not sent.store.asks.list()
    assert not any(entry.module == "E5" and entry.refs.snd_id == request.id
                   for entry in sent.store.journal.list(trace_id=request.trace_id))


@pytest.mark.asyncio
async def test_unconfirmed_and_unknown_person_are_level_zero(sent, make_send):
    person = next(p for p in sent.store.persons.list() if not p.confirmed_by_owner)
    person.global_level = 4
    sent.store.persons.put(person)
    for target in (PersonTarget(person_id=person.id), PersonTarget(person_id="unknown")):
        assert (await sent.gate.submit(make_send(["schedule"], target=target))).status == "waiting_ask"


@pytest.mark.asyncio
async def test_group_minimum_and_private_suggestion(sent, make_send):
    place = sent.store.places.require("sim_qq:project-group")
    place.audience_level = 0
    sent.store.places.put(place)
    result = await sent.gate.submit(make_send(["project_file"]))
    assert result.status == "waiting_ask"
    assert "私下答复" in result.verdict.reason


@pytest.mark.asyncio
async def test_five_label_sources_are_unioned_and_earlier_is_explained(sent, make_send, monkeypatch):
    request = make_send(["chitchat"])
    node = sent.store.nodes.require(request.from_node)
    node.base_labels = [Label(info_class="project_progress", node_id=node.id)]
    node.seen_labels = [Label(info_class="daily_plan"), *node.base_labels]
    sent.store.nodes.put(node)
    monkeypatch.setattr(sent.store, "get_delivery_labels", lambda _: [Label(info_class="schedule")])
    file = FileRef(id=new_id("fil"), path="sample.txt", name="项目说明", mime="text/plain", size=1,
        labels=[Label(info_class="project_file", node_id=node.id)], origin="test")
    sent.store.files.put(file)
    request.content.append(SendContent(type="file", file_id=file.id))
    origin = make_send(["money"], target=OwnerTarget(owner_tier="info"))
    origin.labels = [Label(info_class="money")]
    sent.store.sends.put(origin)
    request.origin_snd_id = origin.id
    result = await sent.gate.submit(request)
    assert {l.info_class for l in result.labels} == {
        "project_progress", "schedule", "project_file", "money", "chitchat", "daily_plan"}
    assert "早先读过" in result.verdict.reason
    assert not sent.store.asks.list()


@pytest.mark.asyncio
async def test_missing_place_and_missing_speaker_are_public(sent, make_send):
    for request in (make_send(["project_file"], person=None),
                    make_send(["project_file"], target=PlaceTarget(place="sim_qq:new-group"))):
        assert (await sent.gate.submit(request)).status == "waiting_ask"


@pytest.mark.asyncio
async def test_scope_node_not_global_and_person_scope_global(sent, make_send):
    junior = next(p for p in sent.store.persons.list() if p.name == "学弟小王")
    target = PersonTarget(person_id=junior.id)
    assert (await sent.gate.submit(make_send(["project_file"], target=target))).status == "sent"
    assert (await sent.gate.submit(make_send(["schedule"], target=target))).status == "waiting_ask"
    request = make_send(target=target)
    request.extra_labels = [Label(info_class="project_file", node_id="another-project")]
    assert (await sent.gate.submit(request)).status == "waiting_ask"


@pytest.mark.asyncio
async def test_duplicate_same_delivery_returns_first_result_and_logs(sent, make_send):
    request = make_send(["project_file"])
    sent.outbound.send = AsyncMock(wraps=sent.outbound.send)
    first = await sent.gate.submit(request)
    duplicate = request.model_copy(deep=True, update={"id": new_id("snd")})
    assert (await sent.gate.submit(duplicate)).id == first.id
    assert (await sent.gate.submit(request)).id == first.id
    assert sent.outbound.send.await_count == 1
    assert any("重复" in e.summary for e in sent.store.journal.list())
    with pytest.raises(AgentError):
        await sent.gate.submit(request.model_copy(update={"content_hash": "different"}))


@pytest.mark.asyncio
async def test_reasons_use_configured_chinese_category_names(sent, make_send):
    sent.config.current.gate.info_class_names["money"] = "账单与付款"
    result = await sent.gate.submit(make_send(["money"]))
    assert "账单与付款" in result.verdict.reason and "money" not in result.verdict.reason
    assert all("money" not in e.summary for e in sent.store.journal.list())


@pytest.mark.asyncio
async def test_current_delivery_unclassified_is_not_marked_earlier(sent, make_send):
    request = make_send()
    sent.store.append_delivery_labels(request.dlv_id, [Label(info_class="unclassified")])
    node = sent.store.nodes.require(request.from_node)
    node.seen_labels = [Label(info_class="unclassified")]
    sent.store.nodes.put(node)
    result = await sent.gate.submit(request)
    assert result.status == "waiting_ask"
    assert "早先读过" not in result.verdict.reason


@pytest.mark.asyncio
async def test_unlabeled_attachment_is_unclassified(sent, make_send):
    request = make_send()
    file = FileRef(id=new_id("fil"), path="sample.txt", name="未分类附件", mime="text/plain", size=1, origin="test")
    sent.store.files.put(file)
    request.content.append(SendContent(type="file", file_id=file.id))
    result = await sent.gate.submit(request)
    assert result.status == "waiting_ask"
    assert [l.info_class for l in result.labels] == ["unclassified"]


@pytest.mark.asyncio
async def test_unclassified_never_flag_is_not_relaxed(sent, make_send):
    rule = sent.store.rules.require("unclassified")
    rule.never = True
    sent.store.rules.put(rule)
    assert (await sent.gate.submit(make_send(["unclassified"]))).status == "blocked"
    assert not sent.store.asks.list()


@pytest.mark.asyncio
async def test_same_id_with_different_content_cannot_trust_a_supplied_hash(sent, make_send):
    request = make_send()
    await sent.gate.submit(request)
    changed = request.model_copy(deep=True)
    changed.content[0].text = "改成另一条内容"
    with pytest.raises(AgentError):
        await sent.gate.submit(changed)


@pytest.mark.asyncio
async def test_unrelated_deliveries_do_not_wait_for_a_slow_send(sent, make_send):
    import asyncio
    first, second = make_send(), make_send()
    started, release = asyncio.Event(), asyncio.Event()
    good_send = sent.outbound.send
    async def send(request):
        if request.id == first.id:
            started.set()
            await release.wait()
        return await good_send(request)
    sent.outbound.send = send
    task = asyncio.create_task(sent.gate.submit(first))
    try:
        await started.wait()
        assert (await asyncio.wait_for(sent.gate.submit(second), timeout=1)).status == "sent"
    finally:
        release.set()
        await task


@pytest.mark.parametrize("labels", [[], ["chitchat"], ["schedule"], ["unclassified"], ["unknown_kind"]])
@pytest.mark.parametrize("reply", [True, False])
async def test_disabled_send_approval_allows_send_with_empty_classes(sent, make_send, labels, reply):
    gate = sent.config.current.gate
    gate.ask_before_send, gate.unprompted_reply_classes = False, []
    rule = sent.store.rules.require("chitchat")
    rule.min_level = 4
    sent.store.rules.put(rule)
    request = make_send(labels)
    if not reply:
        delivery = sent.store.deliveries.require(request.dlv_id)
        delivery.expect = "note"
        sent.store.deliveries.put(delivery)
    result = await sent.gate.submit(request)
    assert (result.status, result.verdict.decision) == ("sent", "allow")
    assert not sent.store.asks.list()


@pytest.mark.parametrize("place,labels,reason", [
    ("sim_qq:project-group", ["money"], "一律不说"),
    ("sim_wechat_owner:teacher-direct", ["chitchat"], "只读账号"),
])
async def test_disabled_asks_keeps_hard_blocks(sent, make_send, place, labels, reason):
    gate = sent.config.current.gate
    gate.ask_before_send, gate.unprompted_reply_classes = False, ["money", "chitchat"]
    sent.outbound.send = AsyncMock(wraps=sent.outbound.send)
    result = await sent.gate.submit(make_send(labels, target=PlaceTarget(place=place)))
    assert (result.status, result.verdict.decision) == ("blocked", "block")
    assert reason in result.verdict.reason
    assert not sent.store.asks.list()
    notice = sent.store.sends.require("snd_gate_block_" + result.id)
    assert notice.status == "sent" and sent.gate.resolve_target(notice) == ["console:owner"]
    assert sent.outbound.send.await_args.args[0].id == "snd_gate_block_" + result.id


@pytest.mark.parametrize("ask_before_send", [True, False])
@pytest.mark.parametrize("label_levels", [True, False])
@pytest.mark.parametrize("target", [PlaceTarget(place="sim_qq:project-group"), PlaceTarget(place="comms:peer"),
    PersonTarget(person_id="ps_00000000000000000000000002")])
async def test_heuristic_credential_requires_approval_independent_of_labels(sent, make_send, ask_before_send,
                                                                          label_levels, target):
    gate = sent.config.current.gate
    gate.ask_before_send, gate.enforce_label_levels = ask_before_send, label_levels
    request = make_send(["unclassified"], target=target)
    request.content[0].text = "password=fixture-only"
    result = await sent.gate.submit(request)
    assert (result.status, result.verdict.decision) == ("waiting_ask", "ask_owner")
    assert "assigned_password_en" in result.verdict.reason and "fixture-only" not in result.verdict.reason
    stored_ask = sent.store.asks.require(result.verdict.ask_id)
    assert "fixture-only" not in stored_ask.model_dump_json()


async def test_external_private_key_attachment_is_hard_blocked(sent, make_send):
    path = sent.store.path / "files" / "synthetic.txt"
    path.parent.mkdir(exist_ok=True)
    path.write_text("-----BEGIN PRIVATE KEY-----\nfixture\n-----END PRIVATE KEY-----", encoding="utf-8")
    file = FileRef(id=new_id("fil"), path=path.name, name=path.name, mime="text/plain", size=21, origin="test")
    sent.store.files.put(file)
    request = make_send()
    request.content.append(SendContent(type="file", file_id=file.id))
    result = await sent.gate.submit(request)
    assert (result.status, result.verdict.decision) == ("blocked", "block")
    assert not sent.store.asks.list()
    notice = sent.store.sends.require("snd_gate_block_" + result.id)
    assert notice.status == "sent" and sent.gate.resolve_target(notice) == ["console:owner"]


@pytest.mark.parametrize("answer, status", [("同意", "dry_run"), ("拒绝", "blocked")])
async def test_owner_answer_controls_heuristic_credential_only(sent, make_send, answer, status):
    sent.config.current.gate.dry_run = True
    request = make_send()
    request.content[0].text = "password=fixture-only"
    waiting = await sent.gate.submit(request)
    assert waiting.status == "waiting_ask"
    await sent.gate.answer(waiting.verdict.ask_id, answer, None, "console")
    result = sent.store.sends.require(request.id)
    assert result.status == status
    assert result.verdict.decided_by == "owner"


@pytest.mark.parametrize(("key", "reason"), [
    ("api_key=", "assigned_api_key_en"),
    ("密钥：", "assigned_api_key_zh"),
])
async def test_owner_approval_releases_high_entropy_shareable_key(sent, make_send, key, reason):
    example = "g3Fn!Q68UzDW+4Hj0kEnS92"
    request = make_send()
    request.content[0].text = key + example
    sent.outbound.send = AsyncMock(wraps=sent.outbound.send)
    waiting = await sent.gate.submit(request)
    assert waiting.status == "waiting_ask" and reason in waiting.verdict.reason
    assert all(call.args[0].id != request.id for call in sent.outbound.send.await_args_list)
    ask_id = waiting.verdict.ask_id
    assert example not in sent.store.asks.require(ask_id).model_dump_json()
    await sent.gate.answer(ask_id, "同意", None, "console")
    result = sent.store.sends.require(request.id)
    assert result.status == "sent" and result.verdict.decided_by == "owner"
    assert sent.outbound.send.await_args.args[0].id == request.id


@pytest.mark.parametrize("text, reason", [
    ("password=FixtureEntropy208467+", "assigned_password_en"),
    ("postgres://fixture:fixture-only@localhost/test", "db_uri_credentials"),
    ("-----BEGIN PRIVATE KEY-----\nfixture", "pem_private_key"),
])
async def test_legacy_approval_cannot_release_hard_credentials(sent, make_send, text, reason):
    request = make_send()
    request.content[0].text = text
    request.verdict = GateVerdict(decision="ask_owner", reason="疑似私密凭据")
    sent.store.sends.put(request)
    ask = await sent.gate.ask_for_send(request)
    answer = await sent.gate.answer(ask.id, "同意", None, "console")
    assert answer.status == "answered" and answer.answer.choice == "同意"
    result = sent.store.sends.require(request.id)
    assert (result.status, result.verdict.decision, result.verdict.ask_id) == ("blocked", "block", ask.id)
    assert reason in result.verdict.reason
    notice = sent.store.sends.require("snd_gate_block_" + result.id)
    assert notice.status == "sent" and sent.gate.resolve_target(notice) == ["console:owner"]
    assert text not in notice.content[0].text
