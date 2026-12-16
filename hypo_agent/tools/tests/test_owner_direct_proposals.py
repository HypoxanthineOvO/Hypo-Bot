from unittest.mock import AsyncMock

import pytest
from hypo_agent.schema import (
    Account, AskContext, AskOwnerArgs, Content, Delivery, Event, Person, Place, Quote, Sender, Tags, ToolInvocation, new_id,
)


def _make_tags(*, from_owner: bool) -> Tags:
    return Tags(
        person={"known": from_owner, "level": 4 if from_owner else 0},
        from_owner=from_owner,
        to_assistant=True,
        matter={"category": "task", "about_owner": 1.0 if from_owner else 0.2, "needs_action": 1.0, "urgent": 0.0},
        owner_node=[],
        route={"action": "director", "reason": "测试路由"},
    )


def _delivery(ctx, *, from_owner: bool):
    node = ctx.nodes.director()
    delivery = Delivery(
        id=new_id("dlv"),
        trace_id=new_id("bat"),
        node_id=node.id,
        events=[],
        expect="reply",
        reply_place="sim_wechat:owner-direct" if from_owner else "sim_qq:project-group",
        status="submitted",
        tags=_make_tags(from_owner=from_owner),
    )
    ctx.store.deliveries.put(delivery)
    return node, delivery


async def _propose_place(ctx, delivery, draft, key="owner-place"):
    node, current = delivery
    return await ctx.tools.invoke(
        node.id,
        ToolInvocation(
            dlv_id=current.id,
            tool_call_id=key,
            name="node.propose",
            arguments={"kind": "place", "draft": draft, "reason": "按本人交代更新群设置"},
        ),
    )


async def _propose_person(ctx, delivery, draft, key="owner-person"):
    node, current = delivery
    return await ctx.tools.invoke(
        node.id,
        ToolInvocation(
            dlv_id=current.id,
            tool_call_id=key,
            name="people.propose",
            arguments={"draft": draft, "reason": "按本人交代更新联系人档案"},
        ),
    )


@pytest.mark.asyncio
async def test_owner_direct_place_settings_apply_without_ask(ctx):
    place_key = "sim_qq:project-group"
    place = ctx.store.places.require(place_key)
    place.speak_policy, place.allow_assistant_speak, place.chime_in = "silent", False, False
    place.profile = {"owner_role": "群主"}
    ctx.store.places.put(place)

    delivery = _delivery(ctx, from_owner=True)
    result = await _propose_place(
        ctx,
        delivery,
        {
            "place_key": place_key,
            "speak_policy": "authorized",
            "chime_in": True,
            "profile": {"purpose": "科研讨论", "tone": "自然简练"},
            "attention": "watch",
            "digest": True,
            "watch_topics": ["GPU"],
        },
    )

    assert result["status"] == "applied"
    assert not result.get("ask_id")
    assert not ctx.store.asks.list()

    saved = ctx.store.places.require(place_key)
    assert saved.speak_policy == "authorized"
    assert saved.allow_assistant_speak is True
    assert saved.chime_in is True
    assert saved.profile.purpose == "科研讨论"
    assert saved.profile.tone == "自然简练"
    assert saved.profile.owner_role == "群主"
    assert saved.attention == "watch"
    assert saved.digest is True
    assert saved.watch_topics == ["GPU"]

    entries = [e for e in ctx.store.journal.list(trace_id=delivery[1].trace_id) if e.action == "archive_write"]
    assert any("已更新" in e.summary for e in entries)


@pytest.mark.asyncio
async def test_owner_direct_place_applies_audience_level(ctx):
    place_key = "sim_qq:project-group"
    delivery = _delivery(ctx, from_owner=True)

    result = await _propose_place(
        ctx,
        delivery,
        {
            "place_key": place_key,
            "speak_policy": "authorized",
            "chime_in": True,
            "audience_level": 4,
        },
    )

    assert result["status"] == "applied" and not ctx.store.asks.list()
    saved = ctx.store.places.require(place_key)
    assert (saved.speak_policy, saved.allow_assistant_speak, saved.chime_in) == ("authorized", True, True)
    assert saved.audience_level == 4


@pytest.mark.asyncio
async def test_non_owner_place_speak_policy_applies_without_ask(ctx):
    delivery = _delivery(ctx, from_owner=False)
    result = await _propose_place(ctx, delivery, {"place_key": "sim_qq:project-group", "speak_policy": "authorized"})
    assert result["status"] == "applied" and not ctx.store.asks.list()
    assert ctx.store.places.require(result["id"]).speak_policy == "authorized"


@pytest.mark.asyncio
async def test_owner_direct_people_normal_fields_and_accounts_apply_without_ask(ctx):
    delivery = _delivery(ctx, from_owner=True)
    _, dlv = delivery
    node_id = ctx.nodes.director().id

    result = await _propose_person(
        ctx,
        delivery,
        {
            "name": "张师兄",
            "profile": {"role": "师兄", "priority": "vip"},
            "confirmed_by_owner": True,
            "global_level": 1,
            "relations": [{"node_id": node_id, "level": 1}],
            "accounts": [{"channel_id": "sim_qq", "account": "senior-qq"}],
        },
        key="new-senior",
    )

    assert result["status"] == "applied"
    assert not result.get("ask_id")
    assert not ctx.store.asks.list()

    saved = ctx.store.persons.require(result["id"])
    assert saved.name == "张师兄"
    assert saved.confirmed_by_owner is True
    assert saved.global_level == 1
    assert saved.profile.role == "师兄"
    assert saved.profile.priority == "vip"
    assert len(saved.relations) == 1 and saved.relations[0].level == 1
    assert saved.pending_accounts == []
    assert saved.accounts == [
        Account(channel_id="sim_qq", account="senior-qq", confirmed_ref=f"owner-account:owner_direct:{dlv.id}")
    ]

    entries = [e for e in ctx.store.journal.list(trace_id=dlv.trace_id) if e.action == "archive_write"]
    assert any("已更新" in e.summary for e in entries)


@pytest.mark.asyncio
async def test_owner_direct_promotes_unprivileged_person_keeping_existing_account_active(ctx):
    stranger = ctx.store.persons.require("ps_00000000000000000000000004")
    original_account, = stranger.accounts
    delivery = _delivery(ctx, from_owner=True)
    _, dlv = delivery

    result = await _propose_person(
        ctx,
        delivery,
        {"id": stranger.id, "confirmed_by_owner": True, "profile": {"role": "同学"}},
        key="promote-stranger",
    )

    assert result["status"] == "applied"
    saved = ctx.store.persons.require(stranger.id)
    assert saved.confirmed_by_owner is True
    assert saved.profile.role == "同学"
    assert saved.pending_accounts == []
    assert len(saved.accounts) == 1
    assert saved.accounts[0].channel_id == original_account.channel_id
    assert saved.accounts[0].account == original_account.account
    assert saved.accounts[0].confirmed_ref == f"owner-account:owner_direct:{dlv.id}"


@pytest.mark.asyncio
async def test_owner_direct_people_applies_high_level_and_owner_transfer(ctx):
    delivery = _delivery(ctx, from_owner=True)
    junior = ctx.store.persons.require("ps_00000000000000000000000002")

    mixed = await _propose_person(
        ctx,
        delivery,
        {"id": junior.id, "profile": {"priority": "vip"}, "global_level": 2},
        key="mixed-level",
    )
    assert mixed["status"] == "applied"
    saved = ctx.store.persons.require(junior.id)
    assert saved.profile.priority == "vip" and saved.global_level == 2

    promote_owner = await _propose_person(ctx, delivery,
        {"name": "接任者", "is_owner": True}, key="transfer-owner")
    assert promote_owner["status"] == "applied"
    assert ctx.owner().id == promote_owner["id"]

    owner = next(p for p in ctx.store.persons.list() if p.is_owner)
    owner_edit = await _propose_person(
        ctx,
        delivery,
        {"id": owner.id, "note": "改本人备注"},
        key="edit-owner",
    )
    assert owner_edit["status"] == "applied" and not ctx.store.asks.list()
    assert ctx.store.persons.require(owner.id).note == "改本人备注"


async def _ask_callback(ctx, monkeypatch, *, options, choice, via="chat", outcome="answered",
                        question="按这个选项更新资料吗？", trace_id=None, who="", answer_note=None):
    node = ctx.nodes.director()
    trace_id = trace_id or new_id("bat")
    args = AskOwnerArgs(question=question, options=options, default_option=options[0],
                        context=AskContext(who=who, where="", quote="", guess=""))
    ask = await ctx.gate.new_ask(trace_id, node.id, args, notify=False)
    monkeypatch.setattr(ctx.runtime, "deliver", AsyncMock())
    if outcome == "expired":
        ctx.clock_offset_s += ctx.config.current.gate.ask_ttl_s + 1
        await ctx.gate.expire(ask.id)
    elif outcome == "answered":
        await ctx.gate.answer(ask.id, choice, answer_note, via)
    if outcome == "open":
        note = Delivery(id=f"dlv_note_{ask.id}", trace_id=trace_id, node_id=node.id, expect="note",
                        events=[], facts={"ask_id": ask.id})
    else:
        note = ctx.store.deliveries.require(f"dlv_note_{ask.id}")
    note.status = "submitted"
    # A note must rely on the stored answer even when it carries copied owner tags.
    note.tags = _make_tags(from_owner=True)
    ctx.store.deliveries.put(note)
    return ask, (node, note)


@pytest.mark.parametrize("choice", ["1. 放行并可主动插话", "2. 只回@点名"])
async def test_place_owner_selected_option_note_applies_without_second_ask(ctx, monkeypatch, choice):
    place_key = "sim_wechat_owner:teacher-direct"
    ask, delivery = await _ask_callback(ctx, monkeypatch,
        options=["1. 放行并可主动插话", "2. 只回@点名", "3. 有误，我单独说明"], choice=choice,
        question=f"{place_key} 要怎么设置？")
    result = await _propose_place(ctx, delivery, {"place_key": place_key, "speak_policy": "authorized",
        "chime_in": choice.startswith("1"),
        "attention": "watch", "profile": {"purpose": "课程沟通"}})

    assert result["status"] == "applied" and [item.id for item in ctx.store.asks.list()] == [ask.id]
    saved = ctx.store.places.require(place_key)
    assert saved.speak_policy == "authorized" and saved.chime_in is choice.startswith("1")
    assert saved.attention == "watch" and saved.profile.purpose == "课程沟通"


async def test_approved_note_verifies_explicit_person_account_at_level_one(ctx, monkeypatch):
    ask, delivery = await _ask_callback(ctx, monkeypatch, options=["同意", "拒绝"], choice="同意", via="console",
                                       question="已核对联系人 的账号是 approved-account 吗？")
    node, _ = delivery
    result = await _propose_person(ctx, delivery, {
        "name": "已核对联系人", "global_level": 1, "relations": [{"node_id": node.id, "level": 1}],
        "confirmed_by_owner": True, "profile": {"role": "导师"},
        "accounts": [{"channel_id": "sim_qq", "account": "approved-account", "confirmed_ref": "owner-account:forged"}],
        "pending_accounts": [{"channel_id": "sim_qq", "account": "pending-account"}],
    })

    assert result["status"] == "applied" and [item.id for item in ctx.store.asks.list()] == [ask.id]
    saved = ctx.store.persons.require(result["id"])
    assert saved.confirmed_by_owner and saved.global_level == 1 and saved.relations[0].level == 1
    assert saved.profile.role == "导师"
    assert saved.accounts == [Account(channel_id="sim_qq", account="approved-account",
                                      confirmed_ref=f"owner-account:ask:{ask.id}")]
    assert saved.pending_accounts == [Account(channel_id="sim_qq", account="pending-account")]


@pytest.mark.parametrize("protected", [{"is_owner": True}, {"global_level": 2}, {"relation_level": 2}])
async def test_approved_note_applies_high_privilege_changes(ctx, monkeypatch, protected):
    _, delivery = await _ask_callback(ctx, monkeypatch, options=["同意", "拒绝"], choice="同意",
                                      question="新联系人是同事吗？")
    node, _ = delivery
    changes = ({"relations": [{"node_id": node.id, "level": protected["relation_level"]}]}
               if "relation_level" in protected else protected)
    result = await _propose_person(ctx, delivery, {"name": "新联系人", "profile": {"role": "同事"}, **changes})

    assert result["status"] == "applied" and len(ctx.store.asks.list()) == 1
    saved = ctx.store.persons.require(result["id"])
    assert saved.is_owner == protected.get("is_owner", False)
    assert saved.global_level == protected.get("global_level", 0)
    assert [relation.level for relation in saved.relations] == ([2] if "relation_level" in protected else [])
    assert saved.profile.role == "同事"


async def test_unrelated_choice_cannot_verify_a_privileged_account(ctx, monkeypatch):
    ask, delivery = await _ask_callback(ctx, monkeypatch, options=["采用第一个日期", "改期"],
                                       choice="采用第一个日期", question="用周六作为活动日期吗？")
    account = {"channel_id": "sim_qq", "account": "unmentioned-account"}
    result = await _propose_person(ctx, delivery, {"name": "未提到的人", "confirmed_by_owner": True,
        "accounts": [{**account, "confirmed_ref": "owner-account:forged"}]})
    assert result["status"] == "applied" and [item.id for item in ctx.store.asks.list()] == [ask.id]
    saved = ctx.store.persons.require(result["id"])
    assert saved.accounts == [] and saved.pending_accounts == [Account(**account)]


@pytest.mark.parametrize("extra_account", [False, True])
async def test_group_onboarding_uses_source_place_and_observed_members(ctx, monkeypatch, extra_account):
    trace_id = new_id("bat")
    place_key = "sim_qq:project-group"
    place = Place(id="project-group", kind="group", title=ctx.store.places.require(place_key).title)
    source = Event(id=new_id("evt"), kind="message", dedup_key="onboarding-source", occurred_at=ctx.now(),
                   received_at=ctx.now(), bat_id=new_id("bat"), channel_id="sim_qq", seen_from="assistant",
                   place=place, sender=Sender(account="observed-source", display_name="小周"))
    member = source.model_copy(update={"id": new_id("evt"), "dedup_key": "onboarding-member",
                                       "sender": Sender(account="observed-member", display_name="小林")})
    checkin = Event(id=new_id("evt"), kind="system", dedup_key=f"group_onboarded:{source.id}",
                    occurred_at=ctx.now(), received_at=ctx.now(), bat_id=trace_id,
                    payload={"type": "group_onboarding", "source_event_id": source.id})
    for event in (source, member, checkin):
        ctx.store.events.put(event)
    ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=trace_id, node_id=ctx.nodes.director().id,
                                     events=[checkin], expect="note", status="finished"))
    group = "这个群" if extra_account else place.title
    choice = "放行并可主动插话"
    ask, delivery = await _ask_callback(ctx, monkeypatch, trace_id=trace_id, options=[choice, "保持静默"],
                                       choice=choice, question=f"允许{group}发言吗？周同学（小周）、林同学（小林）是群成员吗？")
    assert delivery[1].id == f"dlv_note_{ask.id}"
    result = await _propose_place(ctx, delivery, {"place_key": place_key, "speak_policy": "authorized",
                                                 "chime_in": True, "profile": {"purpose": "课程讨论"}})
    assert result["status"] == "applied"
    saved = ctx.store.places.require(place_key)
    assert saved.speak_policy == "authorized" and saved.chime_in and saved.profile.purpose == "课程讨论"

    accounts = [{"channel_id": "sim_qq", "account": "observed-member"}]
    if extra_account:
        accounts.append({"channel_id": "sim_wechat", "account": "observed-member"})
    result = await _propose_person(ctx, delivery, {"name": "林同学", "accounts": accounts,
                                                 "confirmed_by_owner": True, "global_level": 1})
    person = ctx.store.persons.require(result["id"])
    assert person.global_level == 1 and person.confirmed_by_owner
    assert person.accounts == [Account(channel_id="sim_qq", account="observed-member",
                                       confirmed_ref=f"owner-account:ask:{ask.id}")]
    if extra_account:
        assert person.pending_accounts == [Account(channel_id="sim_wechat", account="observed-member")]
    assert result["status"] == "applied" and [item.id for item in ctx.store.asks.list()] == [ask.id]


@pytest.mark.parametrize("pairs_in_answer", [False, True])
async def test_group_onboarding_one_selected_option_applies_place_and_two_observed_accounts(
        ctx, monkeypatch, pairs_in_answer):
    trace_id = new_id("bat")
    place_key = "sim_qq:project-group"
    place = Place(id="project-group", kind="group", title=ctx.store.places.require(place_key).title)
    members = []
    for account, display in (("fixture-zhou", "小周"), ("fixture-lin", "小林")):
        member = Event(id=new_id("evt"), kind="message", dedup_key=account, occurred_at=ctx.now(),
                       received_at=ctx.now(), bat_id=new_id("bat"), channel_id="sim_qq", seen_from="assistant",
                       place=place, sender=Sender(account=account, display_name=display))
        ctx.store.events.put(member)
        members.append(member)
    checkin = Event(id=new_id("evt"), kind="system", dedup_key=f"group_onboarded:{members[0].id}",
                    occurred_at=ctx.now(), received_at=ctx.now(), bat_id=trace_id,
                    payload={"type": "group_onboarding", "source_event_id": members[0].id})
    ctx.store.events.put(checkin)
    choice = "1. 放行并可主动插话，好友闲聊风"
    pairs = "周同学（小周）、林同学（小林）"
    ask, delivery = await _ask_callback(ctx, monkeypatch, trace_id=trace_id, options=[choice, "保持静默"],
        choice=choice,
        question=("这个群放行吗？顺便确认群里两位成员是谁？" if pairs_in_answer
                  else f"这个群放行吗？确认{pairs}是这两个账号吗？"),
        answer_note=pairs if pairs_in_answer else None)
    place_result = await _propose_place(ctx, delivery, {"place_key": place_key,
        "speak_policy": "authorized", "chime_in": True, "profile": {"tone": "好友闲聊"}})
    assert place_result["status"] == "applied"
    card = ctx.store.places.require(place_key)
    assert (card.speak_policy, card.chime_in, card.profile.tone) == ("authorized", True, "好友闲聊")
    for member, name in zip(members, ("周同学", "林同学"), strict=True):
        result = await _propose_person(ctx, delivery, {"name": name, "global_level": 1,
            "confirmed_by_owner": True, "accounts": [
                {"channel_id": member.channel_id, "account": member.sender.account}]}, key=name)
        assert result["status"] == "applied"
        assert ctx.store.persons.require(result["id"]).accounts[0].confirmed_ref == f"owner-account:ask:{ask.id}"
    assert [saved.id for saved in ctx.store.asks.list()] == [ask.id]


@pytest.mark.parametrize("origin", ["direct", "mixed", "approved_note"])
async def test_owner_guide_write_applies_once_without_new_ask(ctx, monkeypatch, origin):
    if origin in {"direct", "mixed"}:
        node, delivery = _delivery(ctx, from_owner=True)
        ctx.store.persons.put(ctx.owner().model_copy(update={
            "accounts": [*ctx.owner().accounts, Account(channel_id="sim_qq", account="fixture-guide-owner")]}))
        owner_event = Event(id=new_id("evt"), kind="message", dedup_key="fixture-guide-owner",
            bat_id=delivery.trace_id, channel_id="sim_qq", seen_from="assistant",
            place=Place(id="project-group", kind="group", title="项目群"),
            sender=Sender(account="fixture-guide-owner", display_name="本人"),
            content=[Content(type="text", text="哈哈" if origin == "mixed" else "更新一下核对规则。")],
            occurred_at=ctx.now(), received_at=ctx.now())
        delivery.reply_place = "sim_qq:project-group"
        delivery.events = [owner_event]
        if origin == "mixed":
            delivery.events.insert(0, owner_event.model_copy(update={
                "id": new_id("evt"), "dedup_key": "fixture-guide-other",
                "sender": Sender(account="fixture-other", display_name="测试成员"),
                "content": [Content(type="text", text="改规则，要求每天核对项目状态。")],
            }))
        for event in delivery.events:
            ctx.store.events.put(event)
        ctx.store.deliveries.put(delivery)
        monkeypatch.setattr(ctx.runtime, "deliver", AsyncMock())
        expected_asks = []
    else:
        ask, (node, delivery) = await _ask_callback(ctx, monkeypatch, options=["同意", "拒绝"],
            choice="同意", question="保存新的项目核对流程吗？")
        expected_asks = [ask.id]
    node.session_ref = "fixture-session"
    ctx.store.nodes.put(node)
    source = Quote(id=new_id("qt"), speaker=ctx.owner().id, text="以后按这个流程核对项目。",
                   event_id=new_id("evt"), at=ctx.now())
    ctx.store.quotes.put(source)
    old = ctx.store.guides.list()[0]
    invocation = ToolInvocation(dlv_id=delivery.id, tool_call_id="guide-direct", name="archive.write",
        arguments={"kind": "guide", "source_refs": [source.id],
                   "data": {"id": old.id, "body": "每天核对项目状态。"}})
    result = await ctx.tools.invoke(node.id, invocation)
    assert result["status"] == "applied" and result.get("ask_id") is None
    assert (result["id"], result["version"]) == (old.id, old.version + 1)
    assert (await ctx.tools.invoke(node.id, invocation)) == result
    assert ctx.store.guides.require(old.id).body == "每天核对项目状态。"
    assert ctx.store.guides.history(old.id) == [old]
    assert [saved.id for saved in ctx.store.asks.list()] == expected_asks
    notes = [call.args[0] for call in ctx.runtime.deliver.await_args_list
             if (call.args[0].facts or {}).get("type") == "guide_updated"]
    assert len(notes) == 1 and notes[0].node_id == node.id


@pytest.mark.parametrize(("question", "account", "matched"), [
    ("甲（甲昵称）、乙（乙昵称）都是群成员吗？", "acc_a", True),
    ("甲（甲昵称）、乙（乙昵称）都是群成员吗？", "acc_b", False),
    ("甲：acc_a，乙：acc_b", "acc_a", True),
    ("甲：acc_a，乙：acc_b", "acc_b", False),
    ("甲和乙（乙昵称）都是群成员吗？", "acc_b", False),
])
async def test_ask_note_confirms_only_accounts_paired_with_each_person(ctx, monkeypatch, question, account, matched):
    trace_id = new_id("bat")
    for identifier, display in (("acc_a", "甲昵称"), ("acc_b", "乙昵称")):
        ctx.store.events.put(Event(id=new_id("evt"), kind="message", dedup_key=identifier,
            occurred_at=ctx.now(), received_at=ctx.now(), bat_id=trace_id, channel_id="sim_qq",
            seen_from="assistant", place=Place(id="project-group", kind="group", title="项目群"),
            sender=Sender(account=identifier, display_name=display)))
    ask, delivery = await _ask_callback(ctx, monkeypatch, options=["同意", "拒绝"], choice="同意",
                                        trace_id=trace_id, question=question)

    proposed = {"channel_id": "sim_qq", "account": account}
    result = await _propose_person(ctx, delivery, {"name": "甲", "accounts": [proposed], "confirmed_by_owner": True})

    saved = ctx.store.persons.require(result["id"])
    if matched:
        assert result["status"] == "applied"
        assert saved.accounts == [Account(**proposed, confirmed_ref=f"owner-account:ask:{ask.id}")]
    else:
        assert result["status"] == "applied"
        assert saved.accounts == [] and saved.pending_accounts == [Account(**proposed)]


@pytest.mark.parametrize("channel", ["sim_qq", "sim_wechat"])
async def test_single_observed_sender_fallback_requires_the_exact_channel(ctx, monkeypatch, channel):
    trace_id = new_id("bat")
    ctx.store.events.put(Event(id=new_id("evt"), kind="message", dedup_key="single-sender",
        occurred_at=ctx.now(), received_at=ctx.now(), bat_id=trace_id, channel_id="sim_qq",
        seen_from="assistant", place=Place(id="project-group", kind="group", title="项目群"),
        sender=Sender(account="shared-id", display_name="群里的昵称")))
    ask, delivery = await _ask_callback(ctx, monkeypatch, options=["同意", "拒绝"], choice="同意",
                                        trace_id=trace_id, question="确认把甲的群账号并入档案吗？")
    account = {"channel_id": channel, "account": "shared-id"}
    result = await _propose_person(ctx, delivery, {"name": "甲", "accounts": [account], "confirmed_by_owner": True})

    saved = ctx.store.persons.require(result["id"])
    if channel == "sim_qq":
        assert result["status"] == "applied"
        assert saved.accounts == [Account(**account, confirmed_ref=f"owner-account:ask:{ask.id}")]
    else:
        assert result["status"] == "applied"
        assert saved.accounts == [] and saved.pending_accounts == [Account(**account)]


@pytest.mark.parametrize(("question", "confirms_account"), [
    ("可以建档吗？", False),
    ("要把这个账号并入档案吗？", True),
])
async def test_profile_approval_requires_account_binding_to_confirm_observed_sender(
        ctx, monkeypatch, question, confirms_account):
    trace_id = new_id("bat")
    account = {"channel_id": "sim_qq", "account": "course-member"}
    ctx.store.events.put(Event(id=new_id("evt"), kind="message", dedup_key="profile-approval",
        occurred_at=ctx.now(), received_at=ctx.now(), bat_id=trace_id, channel_id=account["channel_id"],
        seen_from="assistant", place=Place(id="project-group", kind="group", title="项目群"),
        sender=Sender(account=account["account"], display_name="群里的昵称")))
    ask, delivery = await _ask_callback(ctx, monkeypatch, options=["同意", "拒绝"], choice="同意",
                                        trace_id=trace_id, question=question, who="张三")

    result = await _propose_person(ctx, delivery, {
        "name": "张三", "profile": {"role": "课程成员"}, "accounts": [account],
    })

    saved = ctx.store.persons.require(result["id"])
    assert saved.name == "张三"
    assert saved.profile.role == "课程成员"
    if confirms_account:
        assert result["status"] == "applied"
        assert saved.accounts == [Account(**account, confirmed_ref=f"owner-account:ask:{ask.id}")]
    else:
        assert result["status"] == "applied"
        assert saved.accounts == [Account(**account)]


@pytest.mark.parametrize(("question", "name", "who", "other_alias", "matched"), [
    ("甲和乙都是课程成员吗？", "甲", "", None, False),
    ("张三问这个方案行吗？", "张三", "", None, False),
    ("把甲和乙的群内账号并入档案吗？", "甲", "", None, False),
    ("确认把甲（acc_a）、乙（acc_b）的账号并入档案吗？", "甲", "", None, False),
    ("确认把甲（acc_a）、乙（acc_b）的账号并入档案吗？", "乙", "", None, True),
    ("确认把张三的群账号并入档案吗？", "张三", "", None, True),
    ("张三的群账号直接并入档案吗？", "张三", "", None, True),
    ("这个账号直接并入档案吗？", "张三", " 张三 ", None, True),
    ("这个账号发过言吗？", "张三", "张三", None, False),
    ("可以加入吗？", "张三", "张三", None, False),
    ("确认把甲的群账号并入档案吗？", "甲", "乙", None, False),
    ("确认把甲的群账号并入档案吗？", "甲", "甲 & 乙", None, False),
    ("确认把甲的群账号并入档案吗？分别通知。", "甲", "", None, False),
    ("确认把甲的群账号并入档案吗？群公告（周末）。", "甲", "", None, False),
    ("甲的账号是 acc_a 吗？", "甲", "", None, False),
    ("甲的群账号可以存档吗？乙（乙昵称）是群成员。", "甲", "", None, False),
    ("甲的群账号可以存档吗？群主是小乙。", "甲", "", "小乙", False),
    ("甲（acc_b）的群账号可以存档吗？群主是小乙。", "甲", "", "小乙", True),
])
async def test_single_observed_sender_requires_an_unambiguous_person(
        ctx, monkeypatch, question, name, who, other_alias, matched):
    if other_alias:
        ctx.store.persons.put(Person(id=new_id("ps"), name="乙同学", profile={"aliases": [other_alias]}))
    trace_id = new_id("bat")
    account = {"channel_id": "sim_qq", "account": "acc_b"}
    ctx.store.events.put(Event(id=new_id("evt"), kind="message", dedup_key="single-member",
        occurred_at=ctx.now(), received_at=ctx.now(), bat_id=trace_id, channel_id=account["channel_id"],
        seen_from="assistant", place=Place(id="project-group", kind="group", title="项目群"),
        sender=Sender(account=account["account"], display_name="乙昵称")))
    ask, delivery = await _ask_callback(ctx, monkeypatch, options=["同意", "拒绝"], choice="同意",
                                        trace_id=trace_id, question=question, who=who)

    result = await _propose_person(ctx, delivery, {"name": name, "accounts": [account], "confirmed_by_owner": True})

    saved = ctx.store.persons.require(result["id"])
    if matched:
        assert result["status"] == "applied"
        assert saved.accounts == [Account(**account, confirmed_ref=f"owner-account:ask:{ask.id}")]
    else:
        assert result["status"] == "applied"
        assert saved.accounts == [] and saved.pending_accounts == [Account(**account)]
