"""Tests for Person.profile.interaction_guidance, multi-speaker profiles, place guides, and voice thinking level."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from hypo_agent.archive.guidance import guide_update_facts
from hypo_agent.inbox.paired_places import save_paired_places
from hypo_agent.judge.background import chime_in_rules
from hypo_agent.runtime.context_inject import delivery_facts, load_snapshot, prepare_context, with_delivery_facts
from hypo_agent.schema import (
    Account, AgentError, ArchiveReadArgs, Content, ContextMessage, Delivery, DeliveryContext, Event,
    ArchiveSearchArgs, ArchiveWriteArgs, FileRef, Guide, Label, NodeCard, Person, PersonProfile, Place, PlaceCard,
    Sender, ToolInvocation, new_id,
)
from hypo_agent.schema.base import READONLY_PRIVATE
from hypo_agent.runtime.fact_budget import json_chars
from hypo_agent.runtime.tests.test_contract import settled


def test_speaker_profiles_and_place_guides_inject_for_group_context(ctx):
    now = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)
    peer = Person(
        id="ps_peer",
        name="小林",
        note="初中同学",
        accounts=[Account(channel_id="qq", account="peer_acct")],
        profile=PersonProfile(
            relationship="初中同班好友",
            role="研究生",
            interaction_guidance="前提错了直接客观点破，严禁替他找补。",
        ),
    )
    friend = Person(
        id="ps_friend",
        name="小周同学",
        note="HPC 方向",
        accounts=[Account(channel_id="qq", account="friend_acct")],
        profile=PersonProfile(relationship="初中同班好友", role="面试阶段"),
    )
    ctx.store.persons.put(peer)
    ctx.store.persons.put(friend)
    ctx.store.guides.put(Guide(
        id="g_group_only",
        title="群规范",
        applies_to="place:qq:group_1",
        body="仅该群生效的规范",
        confirmed_at=now,
        version=1,
    ))

    # Group guide must NOT pollute bootstrap instructions of director/manager
    director = ctx.nodes.director()
    boot = ctx.nodes.bootstrap(director)
    assert all("仅该群生效的规范" not in g for g in boot.guides)

    # Triggered by friend, while 小林 spoke in recent_messages
    evt = Event(
        id="evt_1",
        bat_id="bat_1",
        kind="message",
        dedup_key="d1",
        occurred_at=now,
        received_at=now,
        channel_id="qq",
        place=Place(id="group_1", kind="group", title="测试群"),
        sender=Sender(account="friend_acct", display_name="小周同学"),
        content=[Content(type="text", text="gpt本来就是多模态啊")],
    )
    history = ctx.store.events.put(evt.model_copy(update={
        "id": "evt_peer", "dedup_key": "history", "sender": Sender(account="peer_acct", display_name="小林"),
    }))
    dlv = Delivery(
        id="dlv_1",
        trace_id="bat_1",
        node_id=director.id,
        expect="reply",
        events=[evt],
        reply_place="qq:group_1",
        context=DeliveryContext(
            mode="delta",
            recent_messages=[
                ContextMessage(at=now, role="other", evt_id=history.id, speaker="小林", text="gpt为什么只能ocr", place_key="qq:group_1"),
            ],
        ),
    )

    enriched = with_delivery_facts(ctx, director, dlv)
    facts = enriched.facts or {}
    assert facts["requester_profile"]["name"] == "小周同学"
    assert facts["requester_profile"]["role"] == "面试阶段"
    speakers = {p["person_id"]: p for p in facts.get("speaker_profiles", [])}
    assert "ps_peer" in speakers
    assert speakers["ps_peer"]["interaction_guidance"] == "前提错了直接客观点破，严禁替他找补。"
    assert rules_by_id(facts)["g_group_only"]["matched_objects"] == {"place_key": ["qq:group_1"]}
    assert "place_guides" not in facts


def rules_by_id(facts):
    return {rule["id"]: rule for rule in facts.get("layered_rules", [])}


def group_event(ctx, identifier, channel, account, *, text="在吗", at=None, reply_to=None):
    return ctx.store.events.put(Event(id=identifier, bat_id="bat_group", kind="message", dedup_key=identifier,
        occurred_at=at or ctx.now(), received_at=ctx.now(), channel_id=channel, reply_to=reply_to,
        place=Place(id="group", kind="group", title="群聊"),
        sender=Sender(account=account, display_name="平台昵称"), content=[Content(type="text", text=text)]))


@pytest.mark.parametrize("local_card", [True, False])
def test_paired_group_context_and_layered_rules(ctx, local_card):
    ctx.config.current.runtime.delivery_facts_max_chars = 4000
    store = ctx.store
    node = ctx.nodes.director()
    assistant, owner = "sim_wechat", "sim_wechat_owner"
    requester = store.persons.put(Person(id="ps_ask", name="提问人",
        accounts=[Account(channel_id=assistant, account="ask")], profile=PersonProfile(interaction_points=["科幻"])))
    current = store.persons.put(Person(id="ps_current", name="本轮发言人",
        accounts=[Account(channel_id=assistant, account="current")],
        profile=PersonProfile(role="技术同学", interaction_points=["围棋"])))
    recent = store.persons.put(Person(id="ps_recent", name="最新姓名",
        accounts=[Account(channel_id=owner, account="recent")],
        profile=PersonProfile(role="人物角色", interaction_guidance="直接沟通")))
    mentioned = store.persons.put(Person(id="ps_mentioned", name="被提及者"))
    store.persons.put(Person(id="ps_redacted", name="未公开者"))
    local, paired = f"{assistant}:group", f"{owner}:group"
    if local_card:
        store.places.put(PlaceCard(place_key=local, title="当前群名", kind="group",
            tags=["AI", "同学"], watch_topics=["近况"], speak_policy="silent"))
    store.places.put(PlaceCard(place_key=paired, title="配对群名", kind="group", tags=["ai", "水群"],
        watch_topics=["GPU"], speak_policy="authorized", profile={"purpose": "同学交流", "tone": "随意",
        "key_members": [{"person_id": recent.id, "role": "群管理员"}, {"person_id": current.id}, {"person_id": mentioned.id}]}))
    save_paired_places(store, local, paired)
    for identifier, scopes in [
        ("z-place", [f"place:{paired}"]),
        ("a-mixed", [f"place:{paired}", f"place:{local}", "tag:AI", "tag:gpu", f"person:{requester.id}"]),
        ("b-tag", ["tag:水群"]),
        ("c-current", [f"person:{current.id}"]),
        ("d-recent", [f"person:{recent.id}"]),
        ("e-mentioned", [f"person:{mentioned.id}"]),
        ("unmatched", ["place:qq:other", "tag:other", "person:ps_redacted", "global", f"node:{node.id}"]),
    ]:
        store.guides.put(Guide(id=identifier, scopes=scopes, title=identifier, body=("多范围规则详情。" * 250 if identifier == "a-mixed" else f"{identifier} 内容"),
                               confirmed_at=ctx.now(), version=1))
    history = group_event(ctx, "evt_history", owner, "recent")
    delivery = Delivery(id="dlv_layered", trace_id="bat_group", node_id=node.id, expect="reply", reply_place=local,
        events=[group_event(ctx, "evt_current", assistant, "current"), group_event(ctx, "evt_ask", assistant, "ask", text="@被提及者 请看")],
        context=DeliveryContext(recent_messages=[
            ContextMessage(role="other", speaker="旧昵称", evt_id=history.id, text="刚和被提及者聊过"),
            ContextMessage(role="other", speaker="未公开者", text="未公开者", redacted=True),
        ]))
    facts = delivery_facts(ctx, node, delivery)
    outgoing = with_delivery_facts(ctx, node, delivery)
    wire_facts = Delivery.model_validate_json(outgoing.model_dump_json()).facts
    assert {key: value for key, value in wire_facts.items() if key != "peer_quota"} == facts
    assert facts["place_context"] == {"place_key": local, "title": "当前群名" if local_card else "配对群名",
        "kind": "group", "purpose": "同学交流", "tone": "随意", "speak_policy": "silent" if local_card else "unverified",
        "tags": ["AI", "同学", "水群"] if local_card else ["ai", "水群"],
        "watch_topics": ["近况", "GPU"] if local_card else ["GPU"]}
    assert facts["requester_profile"]["interaction_points"] == ["科幻"]
    speakers = {profile["person_id"]: profile for profile in facts["speaker_profiles"]}
    assert speakers.keys() == {current.id, recent.id, mentioned.id}
    assert speakers[current.id]["interaction_points"] == ["围棋"]
    assert speakers[recent.id]["interaction_guidance"] == "直接沟通"
    rules = rules_by_id(facts)
    assert rules["a-mixed"] == {"id": "a-mixed", "version": 1, "title": "a-mixed",
        "matched_layers": ["person", "place", "tag"],
        "matched_objects": {"person_id": [requester.id], "place_key": sorted([local, paired]),
                            "tag": ["ai", "gpu"]}}
    assert rules["c-current"]["matched_objects"] == {"person_id": [current.id]}
    assert rules["d-recent"]["matched_objects"] == {"person_id": [recent.id]}
    assert rules["e-mentioned"]["matched_objects"] == {"person_id": [mentioned.id]}
    assert rules["unmatched"]["matched_layers"] == ["node", "global"]
    assert [row["id"] for row in facts["layered_rules"]].count("a-mixed") == 1
    assert "多范围规则详情" not in str(wire_facts)
    assert "place_guides" not in facts


@pytest.mark.parametrize("snapshot", [True, False])
def test_retry_refreshes_and_clears_context_facts(ctx, snapshot):
    node = ctx.nodes.director()
    place_key = "qq:group"
    ctx.store.places.put(PlaceCard(place_key=place_key, title="初始群名", kind="group", tags=["旧标签"]))
    for account in ("ask", "speaker"):
        ctx.store.persons.put(Person(id=f"ps_{account}", name=account,
            accounts=[Account(channel_id="qq", account=account)], profile=PersonProfile(interaction_points=["围棋"])))
    guide = ctx.store.guides.put(Guide(id="old-place-guide", scopes=[f"place:{place_key}"], body="旧群规则",
        confirmed_at=ctx.now(), version=1))
    delivery = Delivery(id="dlv_retry", trace_id="bat_group", node_id=node.id, expect="reply", reply_place=place_key,
        events=[group_event(ctx, "evt_speaker", "qq", "speaker"), group_event(ctx, "evt_ask", "qq", "ask")],
        facts={"unrelated": "保留"})
    if snapshot:
        prepare_context(ctx, node, delivery, "test-session")
        legacy = load_snapshot(ctx.store, delivery.id)
        legacy["proactive_facts"] = legacy.pop("delivery_facts")
        legacy["proactive_facts"]["place_guides"] = [{"id": guide.id, "body": "旧快照正文"}]
        ctx.store.db.execute("UPDATE meta SET value=? WHERE key=?",
                             (json.dumps(legacy), f"ctx_delivery:{delivery.id}"))
    original = with_delivery_facts(ctx, node, delivery)
    place = ctx.store.places.require(place_key)
    ctx.store.places.put(place.model_copy(update={"title": "更新群名", "tags": ["新标签"]}))
    ctx.store.guides.put(guide.model_copy(update={"scopes": ["tag:新标签"], "body": "新标签规则", "version": 2}))
    requester = ctx.store.persons.require("ps_ask")
    requester.profile.interaction_points = []
    ctx.store.persons.put(requester)
    retried = with_delivery_facts(ctx, node, original)
    current = delivery_facts(ctx, node, original)
    assert retried.facts == {**current, "unrelated": "保留", "peer_quota": original.facts["peer_quota"]}
    assert retried.facts["place_context"]["title"] == "更新群名"
    assert rules_by_id(retried.facts)[guide.id] == {"id": guide.id, "title": guide.id, "version": 2,
        "matched_layers": ["tag"], "matched_objects": {"tag": ["新标签"]}, "body": "新标签规则"}
    assert "place_guides" not in retried.facts
    assert "旧快照正文" not in str(retried.facts)
    assert "interaction_points" not in retried.facts["requester_profile"]
    empty = retried.model_copy(update={"reply_place": None, "events": [], "context": None})
    keys = {"place_context", "place_guides", "speaker_profiles", "requester_profile"}
    assert not keys.intersection(delivery_facts(ctx, node, empty))
    refreshed = with_delivery_facts(ctx, node, empty).facts
    assert not keys.intersection(refreshed)
    assert guide.id not in rules_by_id(refreshed)
    if snapshot:
        assert load_snapshot(ctx.store, delivery.id)["proactive_facts"]["place_context"]["title"] == "初始群名"


async def test_place_members_are_on_demand_at_existing_archive_visibility(ctx):
    store = ctx.store
    person = store.persons.put(Person(id="ps_restricted", name="受限姓名", profile=PersonProfile(role="受限角色")))
    place = store.places.put(PlaceCard(place_key="sim_qq:group", title="群聊", kind="group", audience_level=0,
        profile={"key_members": [{"person_id": person.id}]}))
    node = store.nodes.put(NodeCard(id="nd_chat", name="低可见发言人", kind="chat", scope="群聊",
                                   places=[place.place_key]))
    delivery = Delivery(id="dlv_private_member", trace_id="bat_group", node_id=node.id, expect="reply",
        reply_place=place.place_key, events=[group_event(ctx, "evt_ask", "sim_qq", "ask")])
    lookup = ArchiveReadArgs(id=person.id)
    with pytest.raises(AgentError) as exc:
        await ctx.archive.read(lookup, node.id)
    assert exc.value.error.code == "forbidden"
    prepare_context(ctx, node, delivery, "test-session")
    store.deliveries.put(delivery)
    outgoing = with_delivery_facts(ctx, node, store.deliveries.require(delivery.id))
    assert "key_members" not in outgoing.facts["place_context"]
    assert person.name not in str(outgoing.facts)

    place.audience_level = 4
    store.places.put(place)
    assert (await ctx.archive.read(lookup, node.id)).item.data["profile"]["role"] == person.profile.role
    assert "key_members" not in with_delivery_facts(ctx, node, outgoing).facts["place_context"]


def read_request(delivery, identifier, call_id):
    return ToolInvocation(dlv_id=delivery.id, name="archive.read", tool_call_id=call_id,
                          arguments={"id": identifier})


@pytest.mark.parametrize("confirmed", [True, False])
async def test_chat_person_rule_requires_a_confirmed_requester_account(ctx, confirmed):
    store = ctx.store
    place = store.places.put(PlaceCard(place_key="sim_qq:group", title="讨论群", kind="group"))
    node = store.nodes.put(NodeCard(id="nd_chat", name="发言人", kind="chat", scope="本群", places=[place.place_key]))
    requester = store.persons.put(Person(id="ps_requester", name="陈同学", confirmed_by_owner=confirmed,
        accounts=[Account(channel_id="sim_qq", account="peer")], note="这段经历应保留在档案。"))
    namesake = store.persons.put(Person(id="ps_jiangnan", name="江南", confirmed_by_owner=True))
    event = group_event(ctx, "evt_chat_person", "sim_qq", "peer", text="江南地区的天气如何？")
    store.files.put(FileRef(id="fil_restricted", path="fixture.txt", name="私密附件", mime="text/plain",
                            size=0, origin=event.id, labels=[Label(info_class=READONLY_PRIVATE)]))
    for identifier, person, refs in (("requester-rule", requester, []), ("namesake-rule", namesake, []),
                                      ("restricted-requester-rule", requester, [event.id])):
        store.guides.put(Guide(id=identifier, scopes=[f"person:{person.id}"], body="适用细节。" * 80,
                               source_refs=refs, confirmed_at=ctx.now(), version=1))
    delivery = store.deliveries.put(Delivery(id="dlv_chat_person", trace_id=event.bat_id, node_id=node.id,
        expect="reply", reply_place=place.place_key, events=[event], status="submitted", attempts=1))
    facts = with_delivery_facts(ctx, node, delivery, publish=True).facts
    rules = rules_by_id(facts)
    assert ("requester-rule" in rules) == confirmed
    assert not {"namesake-rule", "restricted-requester-rule"} & rules.keys()
    assert "requester_profile" not in facts and "speaker_profiles" not in facts
    assert requester.note not in str(facts)
    if confirmed:
        assert rules["requester-rule"]["matched_objects"] == {"person_id": [requester.id]}
        read = await ctx.tools.invoke(node.id, read_request(delivery, "guide:requester-rule", "confirmed"))
        assert read["item"]["data"]["body"] == store.guides.require("requester-rule").body
    else:
        with pytest.raises(AgentError, match="未列入本轮目录"):
            await ctx.tools.invoke(node.id, read_request(delivery, "guide:requester-rule", "unconfirmed"))
    with pytest.raises(AgentError, match="未列入本轮目录"):
        await ctx.tools.invoke(node.id, read_request(delivery, "guide:restricted-requester-rule", "restricted"))


async def test_director_private_node_guide_survives_unclassified_owner_source(ctx):
    ctx.config.current.gate.enforce_label_levels = False
    store = ctx.store
    director = ctx.nodes.director()
    director.session_ref = "director-live"
    store.nodes.put(director)
    at = ctx.now()
    source = store.events.put(Event(id=new_id("evt"), bat_id="bat_private_guide", kind="message", dedup_key="owner-guide",
        channel_id="console", occurred_at=at, received_at=at, place=Place(id="owner", kind="direct", title="本人"),
        sender=Sender(account="owner", display_name="本人"), content=[Content(type="text", text="记住附件里的规则")]))
    store.files.put(FileRef(id="fil_owner_unclassified", path="fixture.txt", name="未分类附件", mime="text/plain",
                            size=0, origin=source.id))
    owner_turn = store.deliveries.put(Delivery(id="dlv_owner_guide", trace_id=source.bat_id, node_id=director.id,
        expect="reply", reply_place="console:owner", events=[source], status="submitted", attempts=1))
    body = "这是主任私聊专用的详情。" * 40
    saved = await ctx.archive.write(ArchiveWriteArgs(kind="guide", source_refs=[source.id],
        scopes=[f"node:{director.id}"], data={"title": "专属规则", "body": body}),
        director.id, owner_turn.trace_id, delivery_id=owner_turn.id, notify=False)
    reference = f"guide:{saved.id}"
    assert reference in ctx.nodes.bootstrap(director).instructions
    assert "专属规则" not in ctx.nodes.bootstrap(director).instructions
    assert not store.deliveries.list(trace_id=owner_turn.trace_id, expect="note")
    owner_facts = with_delivery_facts(ctx, director, owner_turn, publish=True).facts
    assert rules_by_id(owner_facts)[saved.id]["matched_layers"] == ["node"]
    read = await ctx.tools.invoke(director.id, read_request(owner_turn, reference, "owner"))
    assert read["item"]["data"]["body"] == body

    group = store.places.put(PlaceCard(place_key="sim_qq:group", title="公开群", kind="group"))
    event = group_event(ctx, "evt_public_guide", "sim_qq", "owner-qq")
    group_turn = store.deliveries.put(owner_turn.model_copy(update={"id": "dlv_public_guide",
        "trace_id": event.bat_id, "reply_place": group.place_key, "events": [event]}))
    assert saved.id not in rules_by_id(with_delivery_facts(ctx, director, group_turn, publish=True).facts)
    with pytest.raises(AgentError, match="未列入本轮目录"):
        await ctx.tools.invoke(director.id, read_request(group_turn, reference, "group"))
    store.guides.put(Guide(id="restricted-group-rule", scopes=[f"place:{group.place_key}"], body="群规则",
        source_refs=[source.id], confirmed_at=ctx.now(), version=1,
        parameters={"chime_in": {"participation": "允许主动接话"}}))
    assert chime_in_rules(ctx, (group,), ctx.now() + timedelta(seconds=1), ()) == ()


def test_short_guide_update_folds_many_references_at_creation_and_submission(ctx):
    node = ctx.nodes.director()
    guide = ctx.store.guides.put(Guide(id="many-sources", title="短规则", body="先核对事实。",
        version=1, confirmed_at=ctx.now(), scopes=[f"node:{node.id}"],
        source_refs=[f"evt_{i:026d}" for i in range(48)], parameters={"reply_rules": ["保留限定条件。"]}))
    old_notice = {"type": "guide_updated", "guide": guide.model_dump(mode="json")}
    note = Delivery(id="dlv_guide_notice", trace_id="bat_notice", node_id=node.id, events=[],
                    expect="note", facts=old_notice)
    assert json_chars(old_notice) > 1500
    ctx.config.current.runtime.delivery_facts_max_chars = 1500
    for facts in (guide_update_facts(guide, max_chars=1500), with_delivery_facts(ctx, node, note).facts):
        assert json_chars(facts) <= 1500
        assert facts["guide"] == {"id": guide.id, "version": 1, "title": "短规则", "body": "先核对事实。",
                                  "parameters": {"reply_rules": ["保留限定条件。"]}}
    assert ctx.store.guides.require(guide.id).source_refs == guide.source_refs


async def test_place_summary_enforces_scope_and_rechecks_cached_member_visibility(ctx):
    store = ctx.store
    person = store.persons.put(Person(id="ps_member", name="私下登记姓名", note="档案细节",
                                     profile=PersonProfile(role="私下登记角色")))
    hidden = store.persons.put(Person(id="ps_hidden", name="另一位成员", profile=PersonProfile(role="私下角色")))
    place = store.places.put(PlaceCard(place_key="sim_qq:group", title="群聊", kind="group", audience_level=4,
        profile={"key_members": [{"person_id": person.id, "role": "群管理员"}, {"person_id": hidden.id}]}))
    other = store.places.put(PlaceCard(place_key="sim_qq:other", title="其他群", kind="group", audience_level=4))
    node = store.nodes.put(NodeCard(id="nd_chat", name="发言人", kind="chat", scope="本群",
                                   places=[place.place_key, other.place_key]))
    delivery = store.deliveries.put(Delivery(id="dlv_group_summary", trace_id="bat_summary", node_id=node.id,
        expect="reply", reply_place=place.place_key, events=[], status="submitted", attempts=1))
    request = read_request(delivery, f"place:{place.place_key}", "summary")
    result = await ctx.tools.invoke(node.id, request)
    assert result["item"]["kind"] == "place_summary"
    assert result["item"]["data"]["key_members"] == [
        {"person_id": person.id, "name": person.name, "role": "群管理员"},
        {"person_id": hidden.id, "name": hidden.name, "role": "私下角色"},
    ]
    assert person.note not in str(result)
    assert await ctx.tools.invoke(node.id, request) == result
    place.audience_level = 0
    store.places.put(place)
    with pytest.raises(AgentError, match="摘要已变更"):
        await ctx.tools.invoke(node.id, request)
    current = await ctx.tools.invoke(node.id, request.model_copy(update={"tool_call_id": "filtered"}))
    assert current["item"]["data"]["key_members"] == [{"role": "群管理员"}]
    assert current["item"]["labels"] == []
    assert "key_members" not in with_delivery_facts(ctx, node, delivery).facts["place_context"]
    with pytest.raises(AgentError, match="当前派送"):
        await ctx.tools.invoke(node.id, read_request(delivery, f"place:{other.place_key}", "other"))


@pytest.mark.parametrize("owner_view", [False, True])
@pytest.mark.parametrize("change", ["disable", "re_pair"])
def test_context_retry_uses_current_group_pairing(ctx, owner_view, change):
    store = ctx.store
    node = ctx.nodes.director()
    assistant, owner = "sim_wechat", "sim_wechat_owner"
    local_channel, old_channel = (owner, assistant) if owner_view else (assistant, owner)
    local, old_peer = f"{local_channel}:group", f"{old_channel}:group"
    member = store.persons.put(Person(id="ps_old_peer", name="旧对端成员"))
    store.places.put(PlaceCard(place_key=local, title="本群", kind="group", tags=["本群标签"]))
    store.places.put(PlaceCard(place_key=old_peer, title="旧对端群", kind="group", tags=["旧标签"],
        watch_topics=["旧话题"], profile={"key_members": [{"person_id": member.id, "role": "旧对端群管理员"}]}))
    save_paired_places(store, f"{assistant}:group", f"{owner}:group")
    for identifier, scope in [("local", "tag:本群标签"), ("old-tag", "tag:旧标签"),
                              ("old-place", f"place:{old_peer}")]:
        store.guides.put(Guide(id=identifier, scopes=[scope], body=identifier, confirmed_at=ctx.now(), version=1))
    delivery = Delivery(id="dlv_pair_retry", trace_id="bat_group", node_id=node.id, expect="reply",
        reply_place=local, events=[group_event(ctx, "evt_ask", local_channel, "ask")])
    prepare_context(ctx, node, delivery, "test-session")
    store.deliveries.put(delivery)
    first = with_delivery_facts(ctx, node, store.deliveries.require(delivery.id))
    assert first.facts["place_context"]["tags"] == ["本群标签", "旧标签"]
    first_rules = rules_by_id(first.facts)
    assert first_rules["old-place"]["matched_objects"] == {"place_key": [old_peer]}
    assert first_rules["old-tag"]["matched_objects"] == {"tag": ["旧标签"]}

    channels = {channel.id: channel for channel in ctx.config.current.channels.channels}
    if change == "disable":
        channels[old_channel].enabled = False
    else:
        channels[owner].paired_with = "sim_qq"
    retried = with_delivery_facts(ctx, node, first)
    assert retried.facts["place_context"]["tags"] == ["本群标签"]
    assert "watch_topics" not in retried.facts["place_context"]
    assert "key_members" not in retried.facts["place_context"]
    updated_rules = rules_by_id(retried.facts)
    assert updated_rules["local"]["body"] == "local"
    assert "old-place" not in updated_rules and "old-tag" not in updated_rules
    assert "place_guides" not in retried.facts


@pytest.mark.parametrize(("source", "redacted"), [
    ("current", False), ("recent_messages", False), ("replied_message", False), ("later_messages", False),
    ("recent_messages", True), ("replied_message", True), ("later_messages", True),
])
def test_person_rules_use_current_and_visible_group_speaker_accounts(ctx, source, redacted):
    store = ctx.store
    node = ctx.nodes.director()
    person = store.persons.put(Person(id="ps_mentioned", name="江南", profile=PersonProfile(role="项目伙伴"),
                                    accounts=[Account(channel_id="sim_wechat", account="other")]))
    guide = store.guides.put(Guide(id="person-rule", scopes=[f"person:{person.id}"], body="人物规则",
                                   confirmed_at=ctx.now(), version=1))
    channel = "sim_wechat"
    at = ctx.now()
    mention = "江南地区的天气如何？"
    message = None
    if source != "current":
        offset = 1 if source == "later_messages" else -1
        message = group_event(ctx, "evt_mention", channel, "other", text=mention, at=at + timedelta(seconds=offset))
        if redacted:
            store.files.put(FileRef(id="fil_restricted", path="fixture.txt", name="私密附件", mime="text/plain",
                size=0, origin=message.id, labels=[Label(info_class=READONLY_PRIVATE)]))
    event = group_event(ctx, "evt_ask", channel, "ask", text=mention if source == "current" else "请看。", at=at,
                        reply_to=message.id if source == "replied_message" else None)
    delivery = Delivery(id="dlv_mentions", trace_id="bat_group", node_id=node.id, expect="reply",
                       reply_place=f"{channel}:group", events=[event])
    prepare_context(ctx, node, delivery, "test-session")
    store.deliveries.put(delivery)
    delivery = store.deliveries.require(delivery.id)
    if message:
        context_message = getattr(delivery.context, source)
        if source != "replied_message":
            context_message, = context_message
        assert context_message.evt_id == message.id and context_message.redacted == redacted
        if source == "replied_message":
            assert not delivery.context.recent_messages
    facts = with_delivery_facts(ctx, node, delivery).facts
    if redacted or source == "current":
        assert "speaker_profiles" not in facts
        assert guide.id not in rules_by_id(facts)
    else:
        assert [(profile["person_id"], profile["role"]) for profile in facts["speaker_profiles"]] == [
            (person.id, person.profile.role)]
        assert rules_by_id(facts)[guide.id]["matched_objects"] == {"person_id": [person.id]}


async def test_chat_delivery_catalog_bounds_facts_and_reads_only_applicable_public_rules(ctx, monkeypatch):
    store = ctx.store
    ctx.config.current.runtime.delivery_facts_max_chars = 1500
    place = store.places.put(PlaceCard(place_key="sim_qq:group", title="讨论群", kind="group",
                                       tags=["讨论"], speak_policy="authorized"))
    node = store.nodes.put(NodeCard(id="nd_chat", name="群聊节点", kind="chat", scope="群聊", places=[place.place_key]))
    event = group_event(ctx, "evt_read_policy", "sim_qq", "peer", text="请核对群里的格式要求")
    body = "保留完整规则与例外。" * 200
    hard = "群里只讨论公开资料。"
    guide = store.guides.put(Guide(id="a-current-policy", title="群聊规则", body=body,
        scopes=[f"place:{place.place_key}", "tag:讨论"], confirmed_at=ctx.now(), version=1,
        parameters={"reply_rules": [hard]}))
    store.files.put(FileRef(id="fil_private", path="fixture.txt", name="受限资料", mime="text/plain",
                            size=0, origin=event.id, labels=[Label(info_class=READONLY_PRIVATE)]))
    for id, scopes, refs in [("other-room-policy", ["place:sim_qq:other"], []),
                             ("private-policy", [f"place:{place.place_key}"], [event.id])]:
        store.guides.put(Guide(id=id, body="受限规则", scopes=scopes, source_refs=refs,
                               confirmed_at=ctx.now(), version=1))
    for i in range(25):
        store.guides.put(Guide(id=f"tag-{i}", title=f"标签规则 {i}", body=body,
                               scopes=["tag:讨论"], confirmed_at=ctx.now(), version=1))
    item = Delivery(id="dlv_read_policy", trace_id=event.bat_id, node_id=node.id, expect="note",
                    reply_place=place.place_key, events=[event])
    captured = []

    def script(_node, outgoing):
        captured.append(outgoing)
        store.guides.put(guide.model_copy(update={"body": "派送后更新的规则正文", "version": 2}))
        return [{"type": "tool_call", "data": {"name": "archive.read", "arguments": {"id": id}}}
                for id in (f"guide:{guide.id}", outgoing.facts["guide_catalog"],
                           "guide:other-room-policy", "guide:private-policy")]

    with pytest.raises(AgentError, match="可见等级"):
        await ctx.archive.read(ArchiveReadArgs(id=guide.id), node.id)
    found = await ctx.archive.search(ArchiveSearchArgs(query="", kinds=["guide"], place_key=place.place_key),
                                     ctx.nodes.director().id)
    assert guide.id in {item.id for item in found.items}
    monkeypatch.setattr(ctx.runtime.backend, "script", script)
    try:
        await ctx.runtime.deliver(item)
        assert (await settled(ctx, ctx.runtime, item)).status == "finished"
    finally:
        await ctx.runtime.stop()
    outgoing, = captured
    facts = outgoing.facts
    assert json_chars(facts) <= 1500
    assert facts["place_context"]["speak_policy"] == "authorized"
    assert rules_by_id(facts)[guide.id]["hard_rules"] == [hard]
    assert body not in str(facts) and "受限规则" not in str(facts)
    ref = store.nodes.require(node.id).session_ref
    results = ctx.runtime.backend.sessions[ref]["tool_results"][item.id]
    read, catalog, other, private = [results[str(i)] for i in range(4)]
    assert read["item"]["data"]["body"] == body
    assert "source_refs" not in read["item"] and read["item"]["labels"] == []
    identifiers = {row["id"] for row in catalog["item"]["data"]["rules"]}
    assert guide.id in identifiers and "tag-24" in identifiers
    assert "other-room-policy" not in identifiers and "private-policy" not in identifiers
    assert other["code"] == private["code"] == "forbidden"
