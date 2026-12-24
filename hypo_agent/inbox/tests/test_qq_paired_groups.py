from datetime import timedelta
import json
from unittest.mock import AsyncMock

import pytest
import yaml

from adapters.qq.config import ChannelBinding
from adapters.qq.mapping import to_raw_event as reader_event
from adapters.qqbot.config import QQBotBinding
from adapters.qqbot.mapping import to_raw_event as bot_event
from hypo_agent.config.models import Channel
from hypo_agent.inbox.paired_places import (
    auto_bind_paired_account, find_counterpart_group_event, find_counterpart_mention_event,
    normalize_mention_text, paired_place_key, save_paired_places,
)
from hypo_agent.runtime.context_inject import confirm_context, prepare_context
from hypo_agent.schema import Account, Delivery, FileRef, Label, Person, PlaceCard, PlaceProfile, new_id
from hypo_agent.schema.base import READONLY_PRIVATE
from hypo_agent.switchboard.processing import pipeline
from hypo_agent.switchboard.routing import GROUP_CHIME_IN, PAIRED_MESSAGE_DUPLICATE
from hypo_agent.switchboard.state import initial_tags
from hypo_agent.switchboard.tagging import read_judge_context


OPENID = "abcd0123abcd0123abcd0123abcd0123"
OWNER_GROUP = "group:1000000011"
ASSISTANT_PLACE = f"qq:{OPENID}"
OWNER_PLACE = f"qq_owner:{OWNER_GROUP}"
TITLE = "样例项目群"
BOT_NAME = "MyAssistant"
BOT_ACCOUNT = "1000000000"
MENTION = "同事说的样例项目是啥呀"
EARLIER = "我想了解样例项目"


@pytest.fixture
def qq(ctx):
    channels = {
        "qq": Channel(id="qq", endpoint="http://adapter/qq", token="fixture", title="群助手",
                      self_account=BOT_ACCOUNT, seen_from="assistant", paired_with="qq_owner",
                      assistant_aliases=[BOT_NAME]),
        "qq_owner": Channel(id="qq_owner", endpoint="http://adapter/qq_owner", token="fixture",
                            self_account="1234567890", seen_from="owner"),
    }
    ctx.config.current.channels.channels.extend(channels.values())
    owner_binding = ChannelBinding(channel_id="qq_owner", account="local",
                                   assistant_accounts=[BOT_ACCOUNT], assistant_names=[BOT_NAME])
    bot_binding = QQBotBinding(allow_all_groups=True)
    base = ctx.now() - timedelta(seconds=30)

    async def receive(channel_id, text, *, offset=0, group=None, sender=None, from_owner=False,
                      group_title=None, mention=True):
        channel = channels[channel_id]
        at = base + timedelta(seconds=offset)
        payload = {"id": new_id("evt"), "timestamp": at.isoformat()}
        if channel_id == "qq":
            payload.update(group_openid=group or OPENID, content=text, group_name=group_title,
                           author={"member_openid": sender or "unknown-member-openid"})
            event_type = "GROUP_AT_MESSAGE_CREATE" if mention else "GROUP_MESSAGE_CREATE"
            raw = bot_event(event_type, payload, channel, bot_binding, received_at=at.timestamp()).event
        else:
            payload.update(conversationId=group or OWNER_GROUP, text=text, kind="text",
                           senderId=sender or "u_group_member", direction="out" if from_owner else "in")
            raw = reader_event(owner_binding, channel, payload, place_title=group_title or TITLE,
                               sender_name="林同事", place_kind="group")
        event, = await ctx.inbox.accept(channel_id, [raw])
        return event

    return receive


def verified_member(ctx, *, owner=False):
    person = ctx.owner() if owner else Person(id="ps_member", name="林同事", confirmed_by_owner=True)
    person.accounts.append(Account(channel_id="qq", account="unknown-member-openid"))
    if not owner:
        person.accounts.append(Account(channel_id="qq_owner", account="u_group_member"))
    ctx.store.persons.put(person)


def preregister_policy(ctx, **fields):
    ctx.store.db.execute("INSERT INTO meta(key,value) VALUES(?,?)",
                         (f"paired_assistant_policy:{OWNER_PLACE}", json.dumps(fields)))


async def route_event(ctx, event):
    batch = ctx.store.batches.require(event.bat_id)
    if batch.status == "open":
        ctx.switchboard.close(batch, "window")
    await pipeline(ctx, ctx.store.batches.require(batch.id))
    return ctx.store.batches.require(batch.id)


@pytest.mark.parametrize("text", [
    MENTION,
    f"@{BOT_NAME} {MENTION}",
    f"＠ＭｙＡｓｓｉｓｔａｎｔ，{MENTION}\n[引用回复：引用前文]",
    f"{BOT_NAME}：{MENTION}\n[QQ 附件：测试图]",
    f"<@!bot> {MENTION}\n[上游未返回附件记录，可按消息编号补查]",
])
def test_normalize_mention_text_matches_both_views(text):
    assert normalize_mention_text(text, BOT_NAME) == "同事说的样例项目是啥呀"
    assert normalize_mention_text(f"@{BOT_NAME} 好") == ""


async def test_auto_pair_copies_only_title_and_preserves_it_for_later_events(ctx, qq):
    verified_member(ctx, owner=True)
    await qq("qq_owner", EARLIER)
    owner_card = ctx.store.places.require(OWNER_PLACE)
    owner_card.allow_assistant_speak = False
    owner_card.speak_policy = "silent"
    ctx.store.places.put(owner_card)
    await qq("qq_owner", f"@{BOT_NAME} {MENTION}", offset=1, from_owner=True)
    event = await qq("qq", MENTION, offset=2)

    assert paired_place_key(ctx.store, ASSISTANT_PLACE) == OWNER_PLACE
    assert paired_place_key(ctx.store, OWNER_PLACE) == ASSISTANT_PLACE
    assistant_card = ctx.store.places.require(ASSISTANT_PLACE)
    assert assistant_card.title == TITLE
    assert assistant_card.allow_assistant_speak is None and assistant_card.speak_policy is None
    checkin, = ctx.store.events.list(kind="system")
    assert checkin.payload["source_event_id"] == event.id
    assert f"「{TITLE}」" in checkin.payload["summary"]
    assert "林同事" in checkin.payload["summary"]

    later = await qq("qq", "另一个问题", offset=3)
    assert later.place.title == OPENID
    assert ctx.store.places.require(ASSISTANT_PLACE).title == TITLE


async def test_bot_first_cannot_claim_owner_by_repeating_owner_text(ctx, qq):
    assistant = await qq("qq", MENTION, offset=1)
    assert not initial_tags(ctx, assistant).from_owner
    await qq("qq_owner", f"@{BOT_NAME} {MENTION}", from_owner=True)
    tags = initial_tags(ctx, assistant)
    assert not tags.from_owner and tags.to_assistant
    assert paired_place_key(ctx.store, ASSISTANT_PLACE) is None


async def test_owner_view_duplicates_are_record_only_and_unmatched_mentions_still_route(ctx, qq, monkeypatch):
    verified_member(ctx, owner=True)
    from hypo_agent.switchboard import processing, routing

    transcribe = AsyncMock(side_effect=processing.transcribe)
    monkeypatch.setattr(processing, "transcribe", transcribe)
    monkeypatch.setattr(routing, "quick_ack", AsyncMock())
    monkeypatch.setattr(ctx.runtime, "deliver", AsyncMock())
    owner = await qq("qq_owner", f"@{BOT_NAME} {MENTION}", from_owner=True)
    await qq("qq", MENTION, offset=1)
    await pipeline(ctx, ctx.store.batches.require(owner.bat_id))
    batch = ctx.store.batches.require(owner.bat_id)
    assert batch.status == "done" and batch.tags.route.action == "record_only"
    journal, = ctx.store.journal.list(trace_id=batch.id, module="B4", action="route")
    assert journal.detail["attention"] == "paired_assistant"
    transcribe.assert_not_awaited()
    assert not ctx.store.deliveries.list(trace_id=batch.id)

    unmatched = await qq("qq_owner", f"@{BOT_NAME} 请帮我处理另一件事", offset=2, from_owner=True)
    await pipeline(ctx, ctx.store.batches.require(unmatched.bat_id))
    batch = ctx.store.batches.require(unmatched.bat_id)
    assert batch.tags.route.action == "director" and batch.tags.from_owner
    transcribe.assert_awaited_once()
    assert len(ctx.store.deliveries.list(trace_id=batch.id)) == 1


async def test_pairing_rejects_ambiguous_groups_and_prefers_closest_in_established_pair(ctx, qq):
    verified_member(ctx)
    other_group = "group:900000001"
    await qq("qq_owner", f"@{BOT_NAME} {MENTION}")
    await qq("qq_owner", f"@{BOT_NAME} {MENTION}", group=other_group, offset=1)
    ambiguous = await qq("qq", MENTION, offset=2)
    assert find_counterpart_mention_event(ctx, ambiguous) is None
    assert paired_place_key(ctx.store, ASSISTANT_PLACE) is None

    await qq("qq_owner", f"@{BOT_NAME} {MENTION}", offset=50)
    await qq("qq", MENTION, offset=51)
    assert paired_place_key(ctx.store, ASSISTANT_PLACE) == OWNER_PLACE
    await qq("qq_owner", f"@{BOT_NAME} {MENTION}", group=other_group, offset=100)
    closest = await qq("qq_owner", f"@{BOT_NAME} {MENTION}", offset=70)
    incoming = await qq("qq", MENTION, offset=90)
    assert find_counterpart_mention_event(ctx, incoming).id == closest.id
    reader = next(channel for channel in ctx.config.current.channels.channels if channel.id == "qq_owner")
    reader.enabled = False
    assert find_counterpart_mention_event(ctx, incoming) is None


async def test_paired_history_merges_into_judge_and_delivery_without_duplicate_or_private_rows(ctx, qq):
    verified_member(ctx, owner=True)
    cfg = ctx.config.current
    cfg.gate.enforce_label_levels = True
    cfg.judges.context_fields = ["history"]
    ctx.store.places.put(PlaceCard(place_key=ASSISTANT_PLACE, title=OPENID, kind="group",
                                  allow_assistant_speak=True, speak_policy="authorized"))
    private = await qq("qq_owner", "仅本人附件正文", offset=-1)
    ctx.store.files.put(FileRef(id=new_id("fil"), path="private.txt", name="private.txt", mime="text/plain",
                               size=1, origin=private.id, labels=[Label(info_class=READONLY_PRIVATE)]))
    await qq("qq_owner", "助手此前的回复", sender=BOT_ACCOUNT)
    earlier = await qq("qq_owner", EARLIER, sender="u_project_member", offset=1)
    owner = await qq("qq_owner", f"@{BOT_NAME} {MENTION}", offset=2, from_owner=True)
    first = await qq("qq", MENTION, offset=3)
    batch = ctx.store.batches.require(first.bat_id)
    batch.tags = initial_tags(ctx, first)
    judge = read_judge_context(ctx, batch, [first], cfg)
    assert judge.place_title == TITLE
    assert [message.text for message in judge.history] == [EARLIER]
    assert "u_project_member" in judge.private_accounts

    node = ctx.nodes.director()
    ref = "qq-test-session"

    def prepare(event):
        delivery = Delivery(id=new_id("dlv"), trace_id=event.bat_id, node_id=node.id,
                            events=[event], expect="reply", reply_place=ASSISTANT_PLACE)
        ctx.store.deliveries.put(delivery)
        prepare_context(ctx, node, delivery, ref)
        return delivery

    delivery = prepare(first)
    assert delivery.context.mode == "window"
    row, = delivery.context.recent_messages
    assert (row.text, row.place_key, row.evt_id) == (EARLIER, OWNER_PLACE, earlier.id)
    confirm_context(ctx.store, delivery.id, ref)
    keys = ctx.store.context_watermark(ref, ASSISTANT_PLACE).keys
    assert earlier.id in keys and first.id in keys and owner.id not in keys

    update = await qq("qq_owner", "群友的新进展", offset=4)
    followup = await qq("qq", "还有新进展吗", offset=5)
    delta = prepare(followup).context
    assert delta.mode == "delta"
    assert [(item.text, item.evt_id) for item in delta.recent_messages] == [("群友的新进展", update.id)]


async def test_same_title_never_pairs_or_inherits_policy(ctx, qq):
    await qq("qq_owner", EARLIER, group_title=f" {TITLE} ")
    owner_card = ctx.store.places.require(OWNER_PLACE)
    owner_card.allow_assistant_speak = False
    owner_card.speak_policy = "silent"
    ctx.store.places.put(owner_card)
    preregister_policy(ctx, speak_policy="authorized", chime_in=True, attention="watch",
                       watch_topics=["引擎"], profile={"purpose": "讨论引擎"}, audience_level=4)

    await qq("qq", "首次收到群消息", group_title=TITLE, offset=1)
    assert paired_place_key(ctx.store, ASSISTANT_PLACE) is None
    assert paired_place_key(ctx.store, OWNER_PLACE) is None
    card = ctx.store.places.require(ASSISTANT_PLACE)
    assert card.title == TITLE and card.speak_policy is None and not card.chime_in
    assert not card.watch_topics and card.audience_level == 0

    other_openid = "0123abcd0123abcd0123abcd0123abcd"
    await qq("qq", "另一群也使用同一群名", group=other_openid, group_title=TITLE, offset=2)
    assert paired_place_key(ctx.store, f"qq:{other_openid}") is None
    assert ctx.store.places.require(f"qq:{other_openid}").speak_policy is None


@pytest.mark.parametrize("case", ["ambiguous", "explicit", "invalid"])
async def test_title_pairing_keeps_ambiguous_groups_and_existing_policy_safe(ctx, qq, case):
    await qq("qq_owner", EARLIER)
    preregister_policy(ctx, speak_policy="authorized" if case != "invalid" else "unknown", chime_in=True)
    if case == "ambiguous":
        await qq("qq_owner", "同名群也有消息", group="group:900000001")
    if case == "explicit":
        ctx.store.places.put(PlaceCard(place_key=ASSISTANT_PLACE, title=TITLE, kind="group", speak_policy="silent"))
    await qq("qq", "首次收到群消息", group_title=TITLE, offset=1)

    assert paired_place_key(ctx.store, ASSISTANT_PLACE) is None
    card = ctx.store.places.require(ASSISTANT_PLACE)
    assert card.speak_policy == ("silent" if case == "explicit" else None)
    assert not card.chime_in


@pytest.mark.parametrize(("choice", "third_channel"), [("help_or_fix", "qq_owner"), ("praise_or_vibe", "qq")])
async def test_paired_chime_in_queues_new_messages_but_deduplicates_mirrors(
        ctx, qq, tmp_path, monkeypatch, choice, third_channel):
    deliver = AsyncMock()
    monkeypatch.setattr(ctx.runtime, "deliver", deliver)
    cfg = ctx.config.current
    cfg.judges.apply_question_rules = True
    fixture = tmp_path / "qq-chime-in.yaml"
    fixture.write_text(yaml.safe_dump({"rules": [
        {"question": "chime_in", "choice": choice, "confidence": 0.95, "keywords": ["聊聊"]},
    ]}), encoding="utf-8")
    cfg.judges.fixture = str(fixture)
    earlier = await qq("qq_owner", EARLIER)
    ctx.switchboard.close(ctx.store.batches.require(earlier.bat_id), "window")
    preregister_policy(ctx, speak_policy="authorized", chime_in=True, profile={"purpose": "讨论引擎"})
    await qq("qq", "已收到群消息", group_title=TITLE, offset=1)
    verified_member(ctx)
    save_paired_places(ctx.store, ASSISTANT_PLACE, OWNER_PLACE)
    trigger = await qq("qq_owner", "聊聊设计甲", offset=2)
    batch = await route_event(ctx, trigger)
    assert batch.tags.route.reason == GROUP_CHIME_IN and batch.tags.chime_in == choice
    assert batch.tags.route.reason_code == "group_chime_in"
    judge = read_judge_context(ctx, batch, [trigger], cfg)
    assert judge.chime_in_eligible and judge.background.purpose == "讨论引擎"
    owner_card = ctx.store.places.require(OWNER_PLACE)
    owner_card.profile = PlaceProfile(purpose="群里讨论近况")
    ctx.store.places.put(owner_card)
    assert read_judge_context(ctx, batch, [trigger], cfg).background.purpose == "群里讨论近况"
    delivery, = ctx.store.deliveries.list(trace_id=batch.id)
    assert delivery.reply_place == ASSISTANT_PLACE
    assert delivery.expect == "note" and delivery.optional_chime_in
    assert [event.id for event in delivery.events] == [trigger.id]
    prepare_context(ctx, ctx.store.nodes.require(delivery.node_id), delivery, "qq-chime-in-session")
    assert delivery.context is not None
    recent = {message.evt_id: message.text for message in delivery.context.recent_messages}
    assert recent[earlier.id] == EARLIER and trigger.id not in recent
    delivery.status = "finished"
    ctx.store.deliveries.put(delivery)

    second = await qq("qq", "聊聊设计乙", offset=3, mention=False)
    second_batch = await route_event(ctx, second)
    assert second_batch.tags.route.reason == GROUP_CHIME_IN
    second_delivery, = ctx.store.deliveries.list(trace_id=second_batch.id)
    second_delivery.status = "finished"
    ctx.store.deliveries.put(second_delivery)
    duplicate = await qq("qq_owner", "聊聊设计乙", offset=4)
    assert (await route_event(ctx, duplicate)).tags.route.reason == PAIRED_MESSAGE_DUPLICATE

    third = await qq(third_channel, "聊聊设计丙", offset=5, mention=False)
    third_batch = await route_event(ctx, third)
    assert third_batch.tags.route.reason == GROUP_CHIME_IN
    third_delivery, = ctx.store.deliveries.list(trace_id=third_batch.id)
    other_channel = "qq" if third_channel == "qq_owner" else "qq_owner"
    fourth = await qq(other_channel, "聊聊设计丁", offset=6, mention=False)
    fourth_batch = await route_event(ctx, fourth)
    assert fourth_batch.tags.route.reason == GROUP_CHIME_IN
    fourth_delivery, = ctx.store.deliveries.list(trace_id=fourth_batch.id)
    assert third_delivery.status == fourth_delivery.status == "queued"
    assert third_delivery.reply_place == fourth_delivery.reply_place == ASSISTANT_PLACE
    assert deliver.await_count == 4


async def test_plain_duplicates_require_a_pair_and_carry_confirmed_speaker_identity(ctx, qq, monkeypatch):
    from hypo_agent.switchboard import processing

    ctx.store.persons.put(Person(id="person-reader-member", name="林同事", confirmed_by_owner=True,
                                 accounts=[Account(channel_id="qq_owner", account="u_group_member")]))
    owner = await qq("qq_owner", "普通群消息")
    bot = await qq("qq", "普通群消息", offset=1, mention=False)
    assert find_counterpart_group_event(ctx, owner) is None
    assert not initial_tags(ctx, bot).person.known

    save_paired_places(ctx.store, ASSISTANT_PLACE, OWNER_PLACE)
    assert find_counterpart_group_event(ctx, owner) is None
    assert not initial_tags(ctx, bot).person.known
    person = ctx.store.persons.require("person-reader-member")
    person.accounts.append(Account(channel_id="qq", account=bot.sender.account))
    ctx.store.persons.put(person)
    assert find_counterpart_group_event(ctx, owner).id == bot.id
    assert initial_tags(ctx, bot).person.person_id == "person-reader-member"
    assert any(a.channel_id == "qq" for a in ctx.store.persons.require("person-reader-member").accounts)
    transcribe = AsyncMock()
    monkeypatch.setattr(processing, "transcribe", transcribe)
    batch = await route_event(ctx, owner)
    assert batch.tags.route.reason == PAIRED_MESSAGE_DUPLICATE
    journal, = ctx.store.journal.list(trace_id=batch.id, module="B4", action="route")
    assert journal.detail["attention"] == "paired_assistant"
    transcribe.assert_not_awaited()
    assert not ctx.store.deliveries.list(trace_id=batch.id)


@pytest.mark.parametrize("mode", ["first-mention", "paired-message"])
async def test_paired_group_message_never_confirms_pending_account(ctx, qq, mode):
    mention = mode == "first-mention"
    if not mention:
        await qq("qq_owner", EARLIER, mention=False)
        await qq("qq", "已收到同群消息", group_title=TITLE, mention=False)
        save_paired_places(ctx.store, ASSISTANT_PLACE, OWNER_PLACE)
    reader = Account(channel_id="qq_owner", account="u_verified_member")
    pending = Account(channel_id="qq", account="bot-verified-member")
    person = Person(id="ps_verified_member", name="已核对群友", confirmed_by_owner=True, global_level=2,
                    accounts=[reader], pending_accounts=[pending])
    ctx.store.persons.put(person)
    text = "给群友同步接下来的具体安排"
    bot = await qq("qq", text, offset=2, sender=pending.account, mention=mention)
    assert ctx.store.persons.require(person.id).pending_accounts == [pending]
    owner = await qq("qq_owner", f"@{BOT_NAME} {text}" if mention else text, offset=3,
                     sender=reader.account, mention=mention)

    saved = ctx.store.persons.require(person.id)
    assert saved.pending_accounts == [pending] and saved.accounts == [reader]
    assert initial_tags(ctx, bot).person.level == 0
    assert auto_bind_paired_account(ctx, bot, owner, person) is None
    assert ctx.store.persons.require(person.id) == saved


async def test_two_speakers_same_mention_never_grants_stranger_identity(ctx, qq):
    save_paired_places(ctx.store, ASSISTANT_PLACE, OWNER_PLACE)
    verified_member(ctx)
    alice = await qq("qq_owner", f"@{BOT_NAME} 收到")
    await qq("qq_owner", f"@{BOT_NAME} 收到", sender="bob", offset=1)
    stranger = await qq("qq", "收到", sender="bob-openid", offset=2)
    assert find_counterpart_mention_event(ctx, stranger) is None
    assert not initial_tags(ctx, stranger).person.known
    assert ctx.store.person_by_account("qq", "bob-openid") is None
    known = await qq("qq", "收到", offset=3)
    assert find_counterpart_mention_event(ctx, known).id == alice.id


@pytest.mark.parametrize("mode", ["owner", "unconfirmed", "conflict"])
async def test_paired_group_binding_keeps_ineligible_accounts_unbound(ctx, qq, mode, caplog):
    reader = Account(channel_id="qq_owner", account="u_paired_member")
    bot_account = Account(channel_id="qq", account="bot-paired-member")
    if mode == "owner":
        person = ctx.owner()
        person.accounts.append(reader)
    else:
        person = Person(id="ps_paired_member", name="群友", confirmed_by_owner=mode != "unconfirmed",
                        accounts=[reader])
    ctx.store.persons.put(person)
    if mode == "conflict":
        other = Person(id="ps_existing_account", name="已有账号的群友", accounts=[bot_account])
        ctx.store.persons.put(other)

    owner = await qq("qq_owner", f"@{BOT_NAME} {MENTION}", sender=reader.account)
    bot = await qq("qq", MENTION, sender=bot_account.account, offset=1)
    assert find_counterpart_group_event(ctx, bot) is None
    assert auto_bind_paired_account(ctx, bot, owner, person) is None
    assert ctx.store.persons.require(person.id).accounts == person.accounts
    assert not ctx.store.journal.list(trace_id=bot.bat_id, module="F1", action="archive_write")
    if mode == "conflict":
        assert ctx.store.persons.require(other.id) == other


@pytest.mark.parametrize("text", ["消息 @MyAssistant", "@MyAssistant 消息", "消息 @MyAssistant 内容", "消息 <@!bot> 内容"])
def test_normalize_mentions_anywhere(text):
    assert normalize_mention_text(text) == ("消息 内容" if "内容" in text else "消息")

def test_normalize_preserves_email():
    assert normalize_mention_text("联系 user@example.com") == "联系 user@example.com"
    assert normalize_mention_text('@MyAssistant 联系 "foo@bar"@example.com') == '联系 "foo@bar"@example.com'


async def test_custom_bot_binding_pairs_configured_channel_ids_and_uses_title(ctx, tmp_path):
    from adapters.qqbot.config import load_config
    from hypo_agent.gate.display import readable
    from hypo_agent.schema import Content, Place, RawEvent, Sender
    from hypo_agent.switchboard.lookup_detail import lookup_detail

    config = ctx.config.current.channels
    assistant = Channel(id="team.bot", title="项目机器人", seen_from="assistant", paired_with="team-view",
                        assistant_aliases=["Team Helper"], endpoint="http://adapter/bot",
                        self_account="team_account", token="fixture")
    owner = Channel(id="team-view", title="成员视角", seen_from="owner", endpoint="http://adapter/owner",
                    self_account="owner_account", token="fixture")
    config.channels.extend([assistant, owner])
    (tmp_path / "channels.yaml").write_text(yaml.safe_dump(config.model_dump()))
    binding_file = tmp_path / "qqbot.yaml"
    binding_file.write_text("channels:\n  - channel_id: team.bot\n    allow_all_groups: true\n")
    binding, bound = load_config(binding_file, tmp_path)
    assert bound == assistant
    assert config.pairings() == {"team.bot": "team-view", "team-view": "team.bot"}

    ctx.store.persons.put(Person(id="ps_team", name="群友", confirmed_by_owner=True, accounts=[
        Account(channel_id=owner.id, account="owner-unknown"), Account(channel_id=assistant.id, account="team-member")]))
    at = ctx.now()
    raw_owner = RawEvent(dedup_key="team-view:test-message", occurred_at=at, seen_from="owner",
                         from_self=False, place=Place(id="room-mirror", kind="group", title=TITLE),
                         sender=Sender(account="owner-unknown", display_name="群友"),
                         mentions_assistant=True, content=[Content(type="text", text=f"@Team Helper {MENTION}")])
    await ctx.inbox.accept(owner.id, [raw_owner])
    raw = bot_event("GROUP_AT_MESSAGE_CREATE",
        {"id": "configured-event", "timestamp": at.isoformat(), "group_openid": OPENID, "content": MENTION,
         "author": {"member_openid": "team-member"}},
        bound, binding.channels[0], received_at=at.timestamp()).event
    event, = await ctx.inbox.accept(bound.id, [raw])
    assert raw.dedup_key.startswith("team.bot:")
    assert paired_place_key(ctx.store, f"team.bot:{OPENID}") == "team-view:room-mirror"
    batch = ctx.store.batches.require(event.bat_id)
    batch.tags = initial_tags(ctx, event)
    assert lookup_detail(ctx, batch, event, None).channel.name == assistant.title
    assert readable(ctx, f"账号 team.bot:{OPENID}") == "账号 对应账号"


async def test_paired_batch_routes_unmatched_message(ctx, qq, monkeypatch):
    verified_member(ctx)
    from hypo_agent.switchboard import processing

    await qq("qq_owner", "先登记群", offset=-5)
    save_paired_places(ctx.store, ASSISTANT_PLACE, OWNER_PLACE)
    await qq("qq", "这一条有镜像", offset=2, mention=False)
    first = await qq("qq_owner", "只在大号收到了这一条", offset=1)
    duplicate = await qq("qq_owner", "这一条有镜像", offset=2)
    assert first.bat_id == duplicate.bat_id
    route = AsyncMock()
    monkeypatch.setattr(processing, "route", route)
    await route_event(ctx, duplicate)
    assert duplicate.id not in {event.id for event in route.await_args.args[2]}
    assert first.id in {event.id for event in route.await_args.args[2]}
    logs = ctx.store.journal.list(trace_id=duplicate.bat_id, module="B4", action="lookup")
    assert any(entry.evt_id == duplicate.id and entry.detail["counterpart_evt_id"] for entry in logs)


async def test_core_reopens_record_only_batch_once_for_late_at(ctx):
    from hypo_agent.schema import Content, Place, RawEvent, Sender
    from hypo_agent.switchboard.processing import record_only

    raw = RawEvent(dedup_key="sim_qq:late-at", occurred_at=ctx.now(), seen_from="assistant",
        from_self=False, place=Place(id="room", kind="group", title="测试群"),
        sender=Sender(account="member", display_name="群友"), content=[Content(type="text", text="需要协助")])
    original, = await ctx.inbox.accept("sim_qq", [raw])
    batch = ctx.store.batches.require(original.bat_id)
    ctx.switchboard.close(batch, "window")
    record_only(ctx, batch, "闲聊", "normal")
    upgrade = raw.model_copy(update={"mentions_assistant": True})
    updated, = await ctx.inbox.accept("sim_qq", [upgrade])
    assert updated.id == original.id and updated.addressed_to_assistant and not updated.mentions_assistant
    batch = ctx.store.batches.require(batch.id)
    assert batch.status == "closed" and batch.stage is None
    record_only(ctx, batch, "群静默", "normal")
    await ctx.inbox.accept("sim_qq", [upgrade, raw])
    assert ctx.store.batches.require(batch.id).status == "done"
    assert ctx.store.events.require(original.id).addressed_to_assistant


async def test_paired_group_dedups_unverified_member_and_owner_without_binding(ctx, qq):
    save_paired_places(ctx.store, ASSISTANT_PLACE, OWNER_PLACE)
    # 1) 未在双侧登记的普通群友 @助手：大号侧应去重为 record_only，只留 Bot 1 份派送，且不写入已确认档案。
    bot_ev = await qq("qq", "麻烦看下作业", sender="stranger-openid", offset=1)
    owner_ev = await qq("qq_owner", f"@{BOT_NAME} 麻烦看下作业", sender="stranger-qq", offset=2)
    await route_event(ctx, bot_ev)
    await route_event(ctx, owner_ev)
    assert ctx.store.batches.require(owner_ev.bat_id).tags.route.action == "record_only"
    assert len(ctx.store.deliveries.list(trace_id=bot_ev.bat_id)) == 1
    assert len(ctx.store.deliveries.list(trace_id=owner_ev.bat_id)) == 0
    assert ctx.store.person_by_account("qq", "stranger-openid") is None

    # 2) 本人 @助手但 Bot 侧 OpenID 未登记：大号侧同样去重为 record_only，不会再向只读大号生成 reply 派送。
    bot_owner = await qq("qq", "帮我查下课表", sender="owner-unregistered-openid", offset=60)
    owner_self = await qq("qq_owner", f"@{BOT_NAME} 帮我查下课表", from_owner=True, offset=61)
    await route_event(ctx, bot_owner)
    await route_event(ctx, owner_self)
    assert ctx.store.batches.require(owner_self.bat_id).tags.route.action == "record_only"
    assert len(ctx.store.deliveries.list(trace_id=owner_self.bat_id)) == 0
    assert len(ctx.store.deliveries.list(trace_id=bot_owner.bat_id)) == 1
    assert ctx.store.person_by_account("qq", "owner-unregistered-openid") is None


async def test_first_owner_reply_recognizes_cross_view_quote_on_non_chatroom_same_platform(ctx):
    from hypo_agent.inbox.paired_places import first_owner_reply
    from hypo_agent.schema import Content, Place, RawEvent, Sender

    ctx.config.current.channels.channels.extend([
        Channel(id="qq_a", title="QQ小号", seen_from="assistant", paired_with="qq_o",
                endpoint="http://adapter/qq_a", self_account="bot-qq", token="fixture", platform="qq"),
        Channel(id="qq_o", title="QQ大号", seen_from="owner", paired_with="qq_a",
                endpoint="http://adapter/qq_o", self_account="owner-qq", token="fixture", platform="qq"),
    ])
    save_paired_places(ctx.store, "qq_a:100001001", "qq_o:100001001")
    at = ctx.now()
    question, = await ctx.inbox.accept("qq_a", [RawEvent(
        dedup_key="qq_a:m-100",
        occurred_at=at,
        seen_from="assistant",
        from_self=False,
        place=Place(id="100001001", kind="group", title="测试群"),
        sender=Sender(account="u-1", display_name="群友"),
        content=[Content(type="text", text="明天几点开会？")],
    )])
    owner_reply, = await ctx.inbox.accept("qq_o", [RawEvent(
        dedup_key="qq_o:m-101",
        occurred_at=at + timedelta(seconds=5),
        seen_from="owner",
        from_self=True,
        place=Place(id="100001001", kind="group", title="测试群"),
        sender=Sender(account="owner-qq", display_name="本人"),
        reply_to="m-100",
        content=[Content(type="text", text="下午两点")],
    )])
    found = first_owner_reply(ctx, question.id, False)
    assert found is not None and found.id == owner_reply.id

