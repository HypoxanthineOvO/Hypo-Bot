from datetime import datetime, timedelta, timezone
import time
from types import SimpleNamespace

import pytest
from adapters.wechat import service
from .conftest import ASSISTANT, OWNER
from .fake_hypo_wechat import FakeServer, agent_message, local_message

GROUP = "10000000001@chatroom"
FRIEND = "wxid_friend0000000003"


@pytest.fixture
def clock(monkeypatch):
    now = datetime(2026, 12, 1, 4, tzinfo=timezone.utc)
    clock = SimpleNamespace(now=now, monotonic=time.monotonic)
    clock.time = lambda: clock.now.timestamp()
    monkeypatch.setattr(service, "time", clock)
    return clock


def add_catchup(state, message, sent_at, recorded_at):
    state.add_event(message["accountId"], dict(message, timestamp=sent_at.isoformat()), origin="catchup")
    state.events[-1]["occurredAt"] = recorded_at.isoformat()


@pytest.mark.parametrize("start_from", ["latest", "beginning"])
async def test_recent_assistant_dm_catchup_after_persisted_baseline(fake, make_adapter, clock, start_from):
    app, core = make_adapter(fake.url, start_from=start_from, page_limit=2)
    baseline = clock.now
    old = baseline - timedelta(minutes=1)
    add_catchup(fake.state, agent_message(1, FRIEND, FRIEND, "首次启动前的消息"), old, baseline)
    async with app.router.lifespan_context(app):
        await app.state.adapter.step()
        assert core.events == [] and app.state.adapter.cursor() == "1"

    reopened, _ = make_adapter(fake.url, core=core, start_from=start_from, page_limit=2)
    async with reopened.router.lifespan_context(reopened):
        adapter = reopened.state.adapter
        assert adapter.baseline_at() == baseline.timestamp()
        clock.now += timedelta(minutes=30)
        add_catchup(fake.state, agent_message(2, FRIEND, FRIEND, "基线前的迟到消息"), old, clock.now)
        add_catchup(fake.state, agent_message(3, FRIEND, FRIEND, "陈年消息"), old - timedelta(days=30), clock.now)
        first = agent_message(4, FRIEND, FRIEND, "追赶中收到的第一条")
        sent = clock.now - timedelta(minutes=25)
        add_catchup(fake.state, first, sent, sent + timedelta(seconds=1))
        add_catchup(fake.state, first, sent, clock.now)
        sent = clock.now - timedelta(seconds=2)
        add_catchup(fake.state, agent_message(5, FRIEND, FRIEND, "追赶中收到的第二条"), sent,
                    sent + timedelta(seconds=1))
        await adapter.step()
        assert adapter.cursor() == "6"
        assert [(event["dedup_key"], event["place"]["kind"], event["content"][0]["text"])
                for event in core.events] == [
            ("wechat:up-4", "direct", "追赶中收到的第一条"),
            ("wechat:up-5", "direct", "追赶中收到的第二条"),
        ]


@pytest.mark.parametrize(("overrides", "window"), [({}, 12 * 3600), ({"recent_catchup_s": 1800}, 1800)])
async def test_legacy_cursor_resumes_catchup_with_configured_window(fake, make_adapter, clock, caplog,
                                                                  overrides, window):
    app, core = make_adapter(fake.url)
    async with app.router.lifespan_context(app):
        fake.state.add_event("wechat", agent_message(1, FRIEND, FRIEND, "游标前的消息"))
        app.state.adapter.set_cursor("1")
        assert app.state.adapter.store.db.execute("SELECT * FROM wechat_state").fetchall() == [("cursor", "1")]

    reopened, _ = make_adapter(fake.url, core=core, **overrides)
    async with reopened.router.lifespan_context(reopened):
        adapter = reopened.state.adapter
        add_catchup(fake.state, agent_message(2, FRIEND, FRIEND, "超出补收窗口"),
                    clock.now - timedelta(seconds=window + 1), clock.now)
        add_catchup(fake.state, agent_message(3, FRIEND, FRIEND, "升级前收到的消息"),
                    clock.now - timedelta(seconds=window), clock.now)
        location = "900001@chatroom"
        add_catchup(fake.state, agent_message(4, location, FRIEND, "旧群历史"),
                    clock.now - timedelta(days=30), clock.now)
        with caplog.at_level("INFO", logger="adapters.wechat"):
            await adapter.step()
        assert adapter.cursor() == "4"
        assert ("wechat", location) not in adapter.shared_groups
        assert [event["dedup_key"] for event in core.events] == ["wechat:up-3"]
        assert f"reason=outside_window delay_s={window + 1:.1f} window_s={window}" in caplog.text
        assert "超出补收窗口" not in caplog.text and FRIEND not in caplog.text


async def test_assistant_catchup_discovers_shared_group_and_deduplicates_owner(fake, make_adapter, clock):
    app, core = make_adapter(fake.url)
    adapter = app.state.adapter
    await adapter.step()
    clock.now += timedelta(minutes=30)
    sent = clock.now - timedelta(seconds=30)
    fake.state.add_event("wechat-local", dict(local_message(1, GROUP, FRIEND, "在线时的大号副本"),
                                             timestamp=sent.isoformat()))
    add_catchup(fake.state, agent_message(1, GROUP, FRIEND, "小号补收"), sent, clock.now)
    await adapter.step()
    assert adapter.shared_groups["wechat", GROUP] == ("wechat_owner", "wechat")
    assert adapter.store.db.execute("SELECT owner, place, message FROM wechat_shared_seen").fetchall() == [
        ("wechat_owner", GROUP, "1:0")]

    fake.state.states["wechat"]["state"] = "catchup"
    add_catchup(fake.state, local_message(1, GROUP, FRIEND, "兜底时的大号副本"), sent, clock.now)
    add_catchup(fake.state, local_message(2, GROUP, FRIEND, "只有大号收到"), sent, clock.now)
    add_catchup(fake.state, agent_message(3, GROUP, FRIEND, "小号较晚的补收"),
                clock.now - timedelta(minutes=25), clock.now)
    add_catchup(fake.state, local_message(4, GROUP, FRIEND, "超出大号兜底窗口"),
                clock.now - timedelta(minutes=25), clock.now)
    await adapter.step()
    assert sorted((event["seen_from"], event["dedup_key"]) for event in core.events) == [
        ("assistant", "wechat:up-1"), ("assistant", "wechat:up-3"),
        ("owner", "wechat_owner:message_0.db:Msg_abc:2")]


async def test_shared_group_owner_fallback_and_catchup(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning", channels=[
        {"channel_id": "wechat_owner", "account": "wechat-local",
         "suppress_places_when_channel_healthy": {"wechat": [GROUP]}},
        {"channel_id": "wechat", "account": "wechat"},
    ])
    adapter = app.state.adapter

    def add(mid, account, origin="live"):
        builder = local_message if account == "wechat-local" else agent_message
        message = builder(mid, GROUP, FRIEND, f"消息 {mid}")
        message["sourceIds"]["serverId"] = str(mid)
        message["timestamp"] = datetime.now(timezone.utc).isoformat()
        fake.state.add_event(account, message, origin=origin)

    add(1, "wechat-local")
    add(1, "wechat")
    await adapter.step()
    fake.state.states["wechat"]["state"] = "offline"
    add(2, "wechat-local")
    add(3, "wechat-local", "catchup")
    await adapter.step()
    fake.state.states["wechat"]["state"] = "live"
    add(2, "wechat", "catchup")
    add(3, "wechat", "catchup")
    add(4, "wechat-local")
    add(4, "wechat")
    await adapter.step()
    assert [(event["seen_from"], event["content"][0]["text"]) for event in core.events] == [
        ("assistant", "消息 1"), ("owner", "消息 2"), ("owner", "消息 3"), ("assistant", "消息 4"),
    ]


async def test_assistant_conversation_directory_auto_discovers_group_without_title(fake, make_adapter):
    fake.state.conversations["wechat"] = [{"id": "upstream-room", "sourceId": GROUP}]
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    fake.state.add_event("wechat-local", local_message(1, GROUP, FRIEND, "在线时跳过大号副本"))
    await adapter.step()
    assert not core.events
    assert adapter.shared_groups["wechat_owner", GROUP] == ("wechat_owner", "wechat")
    assert adapter.store.db.execute(
        "SELECT owner, primary_channel, group_id FROM wechat_auto_shared").fetchall() == [
            ("wechat_owner", "wechat", GROUP)]

    # A new room becomes shared at the next directory refresh.
    other_room = "43210987@chatroom"
    fake.state.conversations["wechat"].append({"id": other_room, "title": "第二个群"})
    adapter.directory.loaded["conversations", "wechat", None] -= adapter.directory.refresh_s
    await adapter.step()
    assert adapter.shared_groups["wechat", other_room] == ("wechat_owner", "wechat")

    fake.state.states["wechat"]["state"] = "offline"
    fake.state.add_event("wechat-local", local_message(2, GROUP, FRIEND, "离线时大号兜底"))
    await adapter.step()
    assert [event["content"][0]["text"] for event in core.events] == ["离线时大号兜底"]


async def test_live_assistant_group_discovery_keeps_primary_copy_and_survives_restart(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    fake.state.add_event("wechat-local", local_message(1, GROUP, FRIEND, "本人大号副本"))
    fake.state.add_event("wechat", agent_message(1, GROUP, FRIEND, "助手小号副本"))
    await adapter.step()
    assert [event["seen_from"] for event in core.events] == ["assistant"]
    assert adapter.shared_groups["wechat", GROUP] == ("wechat_owner", "wechat")
    adapter.store.close()

    restarted, _ = make_adapter(fake.url, core=core, start_from="beginning")
    new = restarted.state.adapter
    assert new.shared_groups["wechat_owner", GROUP] == ("wechat_owner", "wechat")
    assert new.primary_accounts["wechat"] == "wechat"
    fake.state.conversations["wechat"] = [{"id": GROUP}]
    fake.state.add_event("wechat-local", local_message(2, GROUP, FRIEND, "重启后仍跳过大号副本"))
    await new.step()
    assert [event["content"][0]["text"] for event in core.events] == ["助手小号副本"]


async def test_live_group_discovered_after_previous_page_dedups_owner_copy(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning", page_limit=1)
    fake.state.add_event("wechat-local", local_message(1, GROUP, FRIEND, "已经送达的大号副本"))
    fake.state.add_event("wechat", agent_message(1, GROUP, FRIEND, "下一页的小号副本"))
    await app.state.adapter.step()
    assert [event["content"][0]["text"] for event in core.events] == ["已经送达的大号副本"]
    assert app.state.adapter.shared_groups["wechat", GROUP] == ("wechat_owner", "wechat")


@pytest.mark.parametrize("assistant_title", [None, GROUP])
async def test_assistant_room_uses_owner_title_when_missing_or_raw(fake, make_adapter, assistant_title):
    if assistant_title:
        fake.state.conversations["wechat"] = [{"id": GROUP, "title": assistant_title}]
    seed_directory(fake.state)
    app, core = make_adapter(fake.url, start_from="beginning")
    fake.state.add_event("wechat", agent_message(1, GROUP, FRIEND, "群消息"))
    await app.state.adapter.step()
    event, = core.events
    assert event["seen_from"] == "assistant"
    assert event["place"] == {"id": GROUP, "kind": "group", "title": "项目群"}


async def test_link_thumbnail_stays_in_metadata_only(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    link = {"title": "项目文档", "description": "更新说明", "url": "https://example.test/project",
            "thumbnailUrl": "https://cdn.example.test/cover.jpg"}
    message = agent_message(1, GROUP, FRIEND, "[链接]")
    message.update(kind="link", metadata={"link": link})
    fake.state.add_event("wechat", message)
    await app.state.adapter.step()
    event, = core.events
    text = event["content"][0]["text"]
    assert text == "[链接] 项目文档 · 更新说明 · https://example.test/project"
    assert link["thumbnailUrl"] not in text
    assert event["metadata"]["link"] == link


async def test_quotes_link_metadata_and_recall_events_are_forwarded(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    sender = FRIEND
    original = local_message(1, GROUP, sender, "敏感原始正文")
    quote = local_message(2, GROUP, sender, "<appmsg>原始 XML</appmsg>")
    quote["quote"] = {"svrid": "9007199254741999", "content": " 引用摘要 "}
    quote["metadata"] = {"app": {"title": "继续处理"}}
    link = local_message(3, GROUP, sender, "<appmsg>原始 XML</appmsg>", kind="link")
    link["metadata"] = {"app": {"title": "项目文档", "url": "https://example.test/project"}}
    system = local_message(4, GROUP, sender, "有人加入群聊", kind="system")
    recall_kind = local_message(5, GROUP, sender, None, kind="recall")
    recalled = dict(original, recallState="recalled")
    for message in (original, quote, link, system, recall_kind):
        fake.state.add_event("wechat-local", message)
    fake.state.add_event("wechat-local", recalled, type_="message.recalled")
    adapter = app.state.adapter
    await adapter.step()
    await adapter.step()
    first, reply, linked, notice, standalone_recall, recalled = core.events
    assert reply["reply_to"] == "9007199254741999"
    assert reply["content"][0]["text"] == "继续处理\n[引用：引用摘要]"
    assert linked["content"][0]["text"] == "项目文档\nhttps://example.test/project"
    assert notice["passive_system"] and standalone_recall["passive_system"] and recalled["passive_system"]
    assert recalled["dedup_key"] == first["dedup_key"] + ":recall"
    assert recalled["content"][0]["text"] == "[撤回了一条消息]"


async def test_agent_wechat_quote_embedded_text_and_sender_name_are_preserved(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    reply = agent_message(1, FRIEND, OWNER, "可以")
    reply["quote"] = {
        "serverId": "929719279783965171",
        "senderName": "ExampleOwner",
        "embeddedText": "Wave C 现在可以启动吗？",
    }
    fake.state.add_event("wechat", reply)
    await app.state.adapter.step()
    assert len(core.events) == 1
    event = core.events[0]
    assert event["reply_to"] == "929719279783965171"
    assert event["content"][0]["text"] == "可以\n[引用：ExampleOwner：Wave C 现在可以启动吗？]"


async def test_group_quote_reply_targeting_assistant_marks_mentions_assistant(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")

    # 1. agent-wechat: quote.senderId matches assistant self_account
    q_sender = agent_message(1, GROUP, OWNER, "改吧")
    q_sender["quote"] = {
        "serverId": "101",
        "senderId": ASSISTANT,
        "senderName": "MyAssistant",
        "embeddedText": "确认后就能继续改好发布。",
    }
    fake.state.add_event("wechat", q_sender)

    # 2. agent-wechat: quote.direction == "outgoing" on assistant channel
    q_outgoing = agent_message(2, GROUP, OWNER, "就按这个来")
    q_outgoing["quote"] = {
        "serverId": "102",
        "direction": "outgoing",
        "senderName": "MyAssistant",
        "embeddedText": "我再核实一下。",
    }
    fake.state.add_event("wechat", q_outgoing)

    # 3. agent-wechat: quoting another group member must stay False
    q_peer = agent_message(3, GROUP, OWNER, "同意你说的")
    q_peer["quote"] = {
        "serverId": "103",
        "senderId": FRIEND,
        "senderName": "群友",
        "embeddedText": "午饭吃啥",
    }
    fake.state.add_event("wechat", q_peer)

    # 4. agent-wechat: assistant quoting its own message must stay False
    q_self = agent_message(4, GROUP, ASSISTANT, "补充一条", direction="outgoing")
    q_self["quote"] = {
        "serverId": "104",
        "senderId": ASSISTANT,
        "direction": "outgoing",
        "embeddedText": "上一条",
    }
    fake.state.add_event("wechat", q_self)

    # 5. local-reader (when primary wechat channel falls back to offline): quote.fromusr is chatroom JID and quote.chatusr is assistant
    await app.state.adapter.step()
    fake.state.states["wechat"]["state"] = "offline"
    q_local = local_message(5, GROUP, OWNER, "收到")
    q_local["quote"] = {
        "svrid": "105",
        "fromusr": GROUP,
        "chatusr": ASSISTANT,
        "displayname": "MyAssistant",
        "content": "已查清。",
    }
    fake.state.add_event("wechat-local", q_local)

    await app.state.adapter.step()
    assert [event["mentions_assistant"] for event in core.events] == [True, True, False, False, True]


def seed_directory(state):
    state.conversations["wechat-local"] = [
        {"id": FRIEND, "accountId": "wechat-local", "kind": "direct", "sourceId": FRIEND, "title": "田老师"},
        {"id": GROUP, "accountId": "wechat-local", "kind": "group", "sourceId": GROUP, "title": "项目群"}]
    state.contacts["wechat-local"] = [
        {"id": FRIEND, "accountId": "wechat-local", "sourceId": FRIEND, "displayName": "田老师", "remark": "田老师"}]
    state.members[("wechat-local", GROUP)] = [
        {"id": "wxid_member00000000004", "accountId": "wechat-local", "sourceId": "wxid_member00000000004",
         "displayName": "学弟", "conversationId": GROUP}]


@pytest.mark.asyncio
async def test_direct_and_group_messages_map_places_and_senders(fake, make_adapter):
    seed_directory(fake.state)
    app, core = make_adapter(fake.url, start_from="beginning")
    fake.state.add_event("wechat", type_="operation.updated")          # 非消息事件被跳过
    fake.state.add_event("wechat-local", local_message(1, FRIEND, FRIEND, "在吗"))
    fake.state.add_event("wechat-local", local_message(2, GROUP, "wxid_member00000000004", "GPU 模拟器咋样了"))
    fake.state.add_event("wechat-local", local_message(3, FRIEND, OWNER, "在", direction="out"))
    fake.state.add_event("wechat-linux", local_message(4, FRIEND, FRIEND, "别的号"))  # 没映射的账号
    await app.state.adapter.step()
    direct, group, mine = core.events
    assert len(core.events) == 3
    assert direct["dedup_key"] == "wechat_owner:message_0.db:Msg_abc:1"
    assert direct["place"] == {"id": FRIEND, "kind": "direct", "title": "田老师"}
    assert direct["sender"] == {"account": FRIEND, "display_name": "田老师"}
    assert direct["seen_from"] == "owner" and direct["from_self"] is False
    assert direct["content"] == [{"type": "text", "text": "在吗"}]
    assert group["place"] == {"id": GROUP, "kind": "group", "title": "项目群"}
    assert group["sender"] == {"account": "wxid_member00000000004", "display_name": "学弟"}
    # 本人自己发的：如实标 from_self，place 仍是对方私聊
    assert mine["from_self"] is True and mine["sender"]["account"] == OWNER
    assert mine["place"]["id"] == FRIEND
    assert "mentions_owner" not in direct


@pytest.mark.asyncio
async def test_mentions_owner_and_assistant(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    s = fake.state
    s.add_event("wechat-local", local_message(1, GROUP, FRIEND, "@答案 看下", mentions={"users": [OWNER]}))
    s.add_event("wechat-local", local_message(2, GROUP, FRIEND, "小林明天来吗"))            # 称呼提到本人
    s.add_event("wechat-local", local_message(3, GROUP, FRIEND, "@小号", mentions={"users": [ASSISTANT]}))
    s.add_event("wechat-local", local_message(4, GROUP, FRIEND, "@别人", mentions={"users": ["wxid_x"]}))
    assistant_group = "10000000002@chatroom"
    s.add_event("wechat", agent_message(5, assistant_group, FRIEND, "@本人", user_ids=[OWNER]))
    s.add_event("wechat", agent_message(6, assistant_group, FRIEND, "@助手", self_=True))
    s.add_event("wechat", agent_message(7, assistant_group, ASSISTANT, "我自己说的", direction="outgoing"))
    await app.state.adapter.step()
    by_id = {e["dedup_key"].rsplit(":", 1)[-1]: e for e in core.events}
    assert by_id["1"]["mentions_owner"] is True and not by_id["1"]["mentions_assistant"]
    assert by_id["2"]["mentions_owner"] is True
    assert "mentions_owner" not in by_id["3"] and by_id["3"]["mentions_assistant"] is True
    assert "mentions_owner" not in by_id["4"] and not by_id["4"]["mentions_assistant"]
    assert by_id["up-5"]["mentions_owner"] is True and by_id["up-5"]["seen_from"] == "assistant"
    assert by_id["up-6"]["mentions_assistant"] is True
    echo = by_id["up-7"]
    assert echo["from_self"] is True and echo["sender"]["account"] == ASSISTANT


@pytest.mark.asyncio
async def test_duplicate_message_ids_are_sent_once(fake, make_adapter, tmp_path):
    app, core = make_adapter(fake.url, start_from="beginning")
    message = local_message(1, FRIEND, FRIEND, "在吗")
    fake.state.add_event("wechat-local", message)
    fake.state.add_event("wechat-local", message)                       # 同一原始消息两条事件
    fake.state.add_event("wechat-local", dict(message, text="编辑后"), type_="message.created")
    await app.state.adapter.step()
    assert [e["dedup_key"] for e in core.events] == ["wechat_owner:message_0.db:Msg_abc:1"]
    # 游标丢了（比如从头重读），已收过的也不再送
    app.state.adapter.set_cursor("0")
    await app.state.adapter.step()
    assert len(core.events) == 1


@pytest.mark.asyncio
async def test_cursor_survives_disconnect_and_restart(fake, make_adapter, tmp_path):
    fake.state.add_event("wechat-local", local_message(1, FRIEND, FRIEND, "旧消息，首启不补"))
    app, core = make_adapter(fake.url)                                    # start_from=latest
    adapter = app.state.adapter
    await adapter.step()
    assert core.events == [] and adapter.cursor() == "1"
    fake.state.add_event("wechat-local", local_message(2, FRIEND, FRIEND, "第一条"))
    await adapter.step()
    assert [e["content"][0]["text"] for e in core.events] == ["第一条"]
    # 断线：服务停了，期间来了新消息
    fake.stop()
    await adapter.step()
    assert adapter.last_error == "unreachable"
    assert (adapter.health("wechat_owner")).ok is False
    fake.state.add_event("wechat-local", local_message(3, FRIEND, FRIEND, "断线时来的"))
    # 核心也暂时收不下：事件留在适配器里
    restarted = FakeServer(fake.state, fake.port).start()
    try:
        core.fail = True
        await adapter.step()
        assert adapter.cursor() == "3" and len(adapter.store.pending("wechat_owner")) == 1
        # 适配器进程重启，从持久化的位置续读，核心恢复后补送
        adapter.store.close()
        app2, _ = make_adapter(fake.url, core=core)
        core.fail = False
        fake.state.add_event("wechat-local", local_message(4, FRIEND, FRIEND, "重启后来的"))
        await app2.state.adapter.step()
        assert [e["content"][0]["text"] for e in core.events] == ["第一条", "断线时来的", "重启后来的"]
        assert app2.state.adapter.health("wechat_owner").ok is True
    finally:
        restarted.stop()


@pytest.mark.asyncio
async def test_include_and_exclude_places(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning", channels=[
        {"channel_id": "wechat_owner", "account": "wechat-local", "include_places": [GROUP, FRIEND],
         "exclude_places": [FRIEND]},
        {"channel_id": "wechat", "account": "wechat"}])
    fake.state.add_event("wechat-local", local_message(1, FRIEND, FRIEND, "排除"))
    fake.state.add_event("wechat-local", local_message(2, GROUP, FRIEND, "收"))
    fake.state.add_event("wechat-local", local_message(3, "123@chatroom", FRIEND, "不在名单"))
    await app.state.adapter.step()
    assert [e["content"][0]["text"] for e in core.events] == ["收"]


@pytest.mark.asyncio
async def test_gap_is_reported_unhealthy_not_silently_reset(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    adapter.set_cursor("999")
    await adapter.step()
    assert adapter.last_error == "gap" and adapter.cursor() == "999"
    assert adapter.health("wechat").ok is False


async def test_minimal_recall_links_known_message_and_retains_unknown_message(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    original = agent_message(775, FRIEND, FRIEND, "将被撤回")
    fake.state.add_event("wechat", original)
    for message_id in (original["id"], "unknown-message"):
        fake.state.add_event("wechat", original)
        fake.state.events[-1].update(
            type="message.recalled", payload={"sourceData": {"messageId": message_id}, "messageStatus": "recalled"})
    adapter = app.state.adapter
    await adapter.step()
    assert adapter.cursor() == "3"
    _, recall = core.events
    assert recall["dedup_key"] == f"wechat:{original['id']}:recall"
    assert recall["place"]["id"] == FRIEND and recall["passive_system"]
    assert adapter.store.db.execute(
        "SELECT target, conversation FROM wechat_recall_targets ORDER BY rowid").fetchall() == [
        (original["id"], FRIEND), ("unknown-message", "")]


@pytest.mark.parametrize("connection", ["offline", "unknown", None])
async def test_live_collection_keeps_only_owner_copy_when_connection_unclear(fake, make_adapter, connection):
    fake.state.states["wechat"]["upstreamStatus"] = {"connection": connection} if connection else {}
    fake.state.conversations["wechat"] = [{"id": GROUP}]
    app, core = make_adapter(fake.url, start_from="beginning")
    fake.state.add_event("wechat-local", local_message(1, GROUP, FRIEND, "只有本人收到"))
    fake.state.add_event("wechat-local", local_message(2, GROUP, FRIEND, "本人副本"))
    fake.state.add_event("wechat", agent_message(2, GROUP, FRIEND, "助手副本"))
    await app.state.adapter.step()
    fake.state.add_event("wechat", agent_message(1, GROUP, FRIEND, "助手迟到"))
    await app.state.adapter.step()
    assert sorted(event["content"][0]["text"] for event in core.events) == ["助手副本", "只有本人收到"]


async def test_auto_pair_replaced_only_on_complete_directory(fake, make_adapter, monkeypatch):
    other = "other@chatroom"
    fake.state.conversations["wechat"] = [{"id": GROUP}, {"id": other}]
    app, core = make_adapter(fake.url, start_from="beginning", channels=[
        {"channel_id": "wechat_owner", "account": "wechat-local",
         "suppress_places_when_channel_healthy": {"wechat": ["manual@chatroom"]}},
        {"channel_id": "wechat", "account": "wechat"}])
    adapter = app.state.adapter
    await adapter.step()
    adapter.directory.loaded.clear()
    original = adapter.source.pages

    async def interrupted(path):
        yield [{"id": GROUP, "deleted": True}]
        raise service.SourceError("unreachable", "中断")

    monkeypatch.setattr(adapter.source, "pages", interrupted)
    await adapter.refresh_shared_groups()
    assert ("wechat", GROUP) in adapter.shared_groups and ("wechat", other) in adapter.shared_groups
    monkeypatch.setattr(adapter.source, "pages", original)
    adapter.directory.loaded.clear()
    fake.state.conversations["wechat"] = [{"id": GROUP, "deleted": True}]
    fake.state.add_event("wechat-local", local_message(1, GROUP, FRIEND, "已退群"))
    await adapter.step()
    assert list(adapter.shared_groups.values()) == [("wechat_owner", "wechat")] * 2
    assert ("wechat", "manual@chatroom") in adapter.shared_groups
    assert not adapter.store.db.execute("SELECT * FROM wechat_auto_shared").fetchall()
    assert core.events[0]["content"][0]["text"] == "已退群"


async def test_missing_detail_retried_after_restart_without_blocking_page(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    first = agent_message(1, FRIEND, FRIEND, "立即补全")
    late = agent_message(2, FRIEND, FRIEND, "后来补全")
    for msg in (first, late):
        fake.state.add_event("wechat")
        fake.state.events[-1]["payload"] = {"sourceData": {"messageId": msg["id"]},
                                            "messageStatus": {"status": "unavailable"}}
    fake.state.details["wechat", first["id"]] = first
    fake.state.add_event("wechat", agent_message(3, FRIEND, FRIEND, "后续消息"))
    async with app.router.lifespan_context(app):
        await app.state.adapter.step()
        assert app.state.adapter.cursor() == "3"
        assert [e["content"][0]["text"] for e in core.events] == ["立即补全", "后续消息"]
    fake.state.details["wechat", late["id"]] = late
    reopened, _ = make_adapter(fake.url, start_from="beginning", core=core)
    await reopened.state.adapter.step()
    await reopened.state.adapter.step()
    assert [e["content"][0]["text"] for e in core.events] == ["立即补全", "后续消息", "后来补全"]
    assert not reopened.state.adapter.store.db.execute("SELECT * FROM wechat_refetch").fetchall()


async def test_quote_and_member_identity_scoped_to_group(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    for index, room in enumerate([GROUP, "other@chatroom"]):
        fake.state.members["wechat-local", room] = [{"id": FRIEND, "displayName": f"群名{index}"}]
        original = local_message(index * 2 + 1, room, FRIEND, "消息")
        original["sourceIds"]["serverId"] = "123"
        reply = local_message(index * 2 + 2, room, FRIEND, "收到")
        reply["quote"] = {"svrid": "123", "content": "消息", "displayname": "原作者"}
        fake.state.add_event("wechat-local", original)
        fake.state.add_event("wechat-local", reply)
    await app.state.adapter.step()
    for index in range(2):
        original, reply = core.events[index * 2:index * 2 + 2]
        assert reply["reply_to"] == original["dedup_key"].split(":", 1)[1]
        assert "原作者：消息" in reply["content"][0]["text"]
        assert reply["sender"]["display_name"] == f"群名{index}"


@pytest.mark.parametrize("early", [True, False])
async def test_standalone_recall_targets_original_and_blocks_late_media(fake, make_adapter, early):
    app, core = make_adapter(fake.url, start_from="beginning", attachment_pending_retry_delays_s=[])
    account = "wechat-local"
    original = local_message(42, GROUP, FRIEND, None, kind="image")
    recall = local_message(99, GROUP, FRIEND, None, kind="recall")
    recall["metadata"]["recall"] = {"session": GROUP, "newmsgid": "42"}
    if not early:
        fake.state.add_event(account, original)
        await app.state.adapter.step()
    fake.state.requests.clear()
    fake.state.add_event(account, recall, type_="message.recalled")
    fake.state.add_event(account, original)
    other = local_message(43, "other@chatroom", FRIEND, "别群同号")
    other["sourceIds"]["serverId"] = "42"
    fake.state.add_event(account, other)
    fake.state.add_event(account, type_="attachment.updated")
    fake.state.events[-1]["payload"] = {"attachments": [
        {"id": "a", "status": "available", "messageId": original["id"]}]}
    await app.state.adapter.step()
    key = "wechat_owner:" + original["id"]
    assert [event["dedup_key"] for event in core.events] == (
        ([] if early else [key]) + [key + ":recall", "wechat_owner:" + other["id"]])
    assert core.events[-2]["passive_system"]
    assert not any("attachments" in path for _, path, _ in fake.state.requests)


async def test_minimal_recall_before_body_suppresses_download(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    message = dict(agent_message(501, FRIEND, FRIEND, None), kind="image")
    fake.state.add_event("wechat", type_="message.recalled")
    fake.state.events[-1]["payload"] = {"sourceData": {"messageId": message["id"]}}
    await app.state.adapter.step()
    fake.state.add_event("wechat", message)
    await app.state.adapter.step()
    notice, = core.events
    assert notice["dedup_key"] == "wechat:up-501:recall" and notice["passive_system"]
    assert not any("attachments" in path for _, path, _ in fake.state.requests)


async def test_directory_load_failure_backs_off_before_retrying():
    from adapters.wechat.service import Directory

    calls = 0

    class FailingSource:
        async def pages(self, path):
            nonlocal calls
            calls += 1
            raise RuntimeError("boom")
            yield []

    directory = Directory(FailingSource(), "test", refresh_s=300.0, retry_after_s=60.0)
    assert await directory.title("wechat", "room@chatroom") is None
    assert await directory.title("wechat", "room@chatroom") is None
    assert calls == 1

