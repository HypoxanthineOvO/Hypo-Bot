import pytest
from .conftest import ASSISTANT, OWNER
from .fake_hypo_qq import FakeServer, bot_message, qq_message

GROUP = "group:1004452001"
FRIEND = "u_friend_stable_0003"
DIRECT = f"c2c:{FRIEND}"


async def test_missing_directory_uses_group_card_and_sender_name(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    for mid, place in enumerate((GROUP, DIRECT), 1):
        message = qq_message(mid, place, FRIEND, "在吗")
        message["metadata"].update(groupCard="群名片", senderName="昵称")
        fake.state.add_event("qq-local", message)
    await app.state.adapter.step()
    group, direct = core.events
    assert group["sender"]["display_name"] == "群名片"
    assert direct["sender"]["display_name"] == "昵称"


def seed_directory(state):
    state.conversations["qq-local"] = [
        {"id": DIRECT, "accountId": "qq-local", "kind": "direct", "sourceId": FRIEND, "title": "田老师"},
        {"id": GROUP, "accountId": "qq-local", "kind": "group", "sourceId": GROUP, "title": "项目群"}]
    state.contacts["qq-local"] = [
        {"id": FRIEND, "accountId": "qq-local", "sourceId": FRIEND, "displayName": "田老师", "remark": "田老师"}]
    state.members[("qq-local", GROUP)] = [
        {"id": "qq_member_stable_0004", "accountId": "qq-local", "sourceId": "qq_member_stable_0004",
         "displayName": "学弟", "conversationId": GROUP}]


@pytest.mark.asyncio
async def test_direct_and_group_messages_map_places_and_senders(fake, make_adapter):
    seed_directory(fake.state)
    app, core = make_adapter(fake.url, start_from="beginning")
    fake.state.add_event("qq", type_="operation.updated")          # 非消息事件被跳过
    fake.state.add_event("qq-local", qq_message(1, DIRECT, FRIEND, "在吗"))
    fake.state.add_event("qq-local", qq_message(2, GROUP, "qq_member_stable_0004", "GPU 模拟器咋样了"))
    fake.state.add_event("qq-local", qq_message(3, DIRECT, OWNER, "在", direction="out"))
    fake.state.add_event("qq-spare", qq_message(4, DIRECT, FRIEND, "别的号"))  # 没映射的账号
    await app.state.adapter.step()
    direct, group, mine = core.events
    assert len(core.events) == 3
    assert direct["dedup_key"] == "qq_owner:c2c:g1:1"
    assert direct["place"] == {"id": DIRECT, "kind": "direct", "title": "田老师"}
    assert direct["sender"] == {"account": FRIEND, "display_name": "田老师"}
    assert direct["seen_from"] == "owner" and direct["from_self"] is False
    assert direct["content"] == [{"type": "text", "text": "在吗"}]
    assert group["place"] == {"id": GROUP, "kind": "group", "title": "项目群"}
    assert group["sender"] == {"account": "qq_member_stable_0004", "display_name": "学弟"}
    # 本人自己发的：如实标 from_self，place 仍是对方私聊
    assert mine["from_self"] is True and mine["sender"]["account"] == OWNER
    assert mine["place"]["id"] == DIRECT
    assert "mentions_owner" not in direct


@pytest.mark.asyncio
async def test_local_reader_contract_without_structured_mentions(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    await adapter.directory.title_and_kind("qq-local", GROUP)  # 新群不在已加载的缓存里
    s = fake.state
    s.add_event("qq-local", qq_message(1, GROUP, FRIEND, "小林来一下", mentions=None), origin="live")
    s.add_event("qq-local", qq_message(2, DIRECT, FRIEND, "@某人 看一下", mentions=None), origin="live")
    s.add_event("qq-local", qq_message(3, DIRECT, OWNER, "小林收到", direction="out", mentions=None), origin="live")
    s.add_event("qq-local", qq_message(4, GROUP, FRIEND, "旧消息", mentions=None), origin="catchup")
    await adapter.step()
    group, direct, outgoing = core.events
    assert adapter.cursor() == "4"
    assert group["place"] == {"id": GROUP, "kind": "group", "title": GROUP}
    assert group["sender"]["account"] == FRIEND and group["from_self"] is False
    assert group["mentions_owner"] is True
    assert direct["place"] == {"id": DIRECT, "kind": "direct", "title": DIRECT}
    assert "mentions_owner" not in direct
    assert outgoing["from_self"] is True and outgoing["sender"]["account"] == OWNER
    assert outgoing["place"]["id"] == DIRECT and "mentions_owner" not in outgoing


@pytest.mark.asyncio
async def test_prefix_overrides_directory_kind_and_unclassified_is_skipped(fake, make_adapter, caplog):
    app, core = make_adapter(fake.url, start_from="beginning")
    s = fake.state
    s.conversations["qq-local"] = [{"id": GROUP, "kind": "direct", "title": "项目群"},
                                  {"id": "old-group", "kind": "group", "title": "旧群"}]
    s.add_event("qq-local", qq_message(1, GROUP, FRIEND, "有前缀"))
    s.add_event("qq-local", qq_message(2, "old-group", FRIEND, "有名录"))
    skipped = s.add_event("qq-local", qq_message(3, "unknown-3", FRIEND, "类型未知"))
    adapter = app.state.adapter
    await adapter.step()
    assert adapter.cursor() == skipped
    assert [e["place"] for e in core.events] == [
        {"id": GROUP, "kind": "group", "title": "项目群"},
        {"id": "old-group", "kind": "group", "title": "旧群"},
    ]
    assert f"跳过会话类型未知的事件 {skipped}" in caplog.text


@pytest.mark.asyncio
async def test_mentions_owner_and_assistant(fake, make_adapter):
    seed_directory(fake.state)
    app, core = make_adapter(fake.url, start_from="beginning")
    s = fake.state
    s.add_event("qq-local", qq_message(1, GROUP, FRIEND, "@答案 看下", mentions={"users": [OWNER]}))
    s.add_event("qq-local", qq_message(2, GROUP, FRIEND, "小林明天来吗"))            # 称呼提到本人
    s.add_event("qq-local", qq_message(3, GROUP, FRIEND, "@助手", mentions={"users": [ASSISTANT]}))
    s.add_event("qq-local", qq_message(4, GROUP, FRIEND, "@别人", mentions={"users": ["qq_x"]}))
    s.add_event("qq", bot_message(5, GROUP, FRIEND, "@本人", user_ids=[OWNER]))
    s.add_event("qq", bot_message(6, GROUP, FRIEND, "@助手", self_=True))
    s.add_event("qq", bot_message(7, GROUP, ASSISTANT, "我自己说的", direction="outgoing"))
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
    message = qq_message(1, DIRECT, FRIEND, "在吗")
    fake.state.add_event("qq-local", message)
    fake.state.add_event("qq-local", message)                       # 同一原始消息两条事件
    fake.state.add_event("qq-local", dict(message, text="编辑后"), type_="message.created")
    await app.state.adapter.step()
    assert [e["dedup_key"] for e in core.events] == ["qq_owner:c2c:g1:1"]
    # 游标丢了（比如从头重读），已收过的也不再送
    app.state.adapter.set_cursor("0")
    await app.state.adapter.step()
    assert len(core.events) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("has_recall_notice", [True, False])
async def test_in_place_recall_is_forwarded_once_alongside_original(fake, make_adapter, has_recall_notice):
    app, core = make_adapter(fake.url, start_from="beginning")
    message = qq_message(1, GROUP, FRIEND, "原消息")
    recall = {**message, "recallState": "recalled"}
    if has_recall_notice:
        recall.update(kind="recall", direction="system", text="对方撤回了一条消息",
                      metadata={"segments": [{"rawType": 8}], "systemEvent": "recall"})
    fake.state.add_event("qq-local", message)
    await app.state.adapter.step()
    fake.state.add_event("qq-local", recall, type_="message.recalled")
    fake.state.add_event("qq-local", recall, type_="message.recalled")
    await app.state.adapter.step()

    original, notice = core.events
    assert notice["dedup_key"] == original["dedup_key"] + ":recall"
    assert "passive_system" not in original and notice["passive_system"] is True
    assert notice["sender"] == {"account": "system", "display_name": "系统提示"}
    expected = "[系统提示：对方撤回了一条消息]" if has_recall_notice else "[撤回了一条消息]"
    assert notice["content"] == [{"type": "text", "text": expected}]


@pytest.mark.asyncio
async def test_cursor_survives_disconnect_and_restart(fake, make_adapter, tmp_path):
    fake.state.add_event("qq-local", qq_message(1, DIRECT, FRIEND, "旧消息，首启不补"))
    app, core = make_adapter(fake.url)                                    # start_from=latest
    adapter = app.state.adapter
    await adapter.step()
    assert core.events == [] and adapter.cursor() == "1"
    fake.state.add_event("qq-local", qq_message(2, DIRECT, FRIEND, "第一条"))
    await adapter.step()
    assert [e["content"][0]["text"] for e in core.events] == ["第一条"]
    # 断线：服务停了，期间来了新消息
    fake.stop()
    await adapter.step()
    assert adapter.last_error == "unreachable"
    assert (adapter.health("qq_owner")).ok is False
    fake.state.add_event("qq-local", qq_message(3, DIRECT, FRIEND, "断线时来的"))
    # 核心也暂时收不下：事件留在适配器里
    restarted = FakeServer(fake.state, fake.port).start()
    try:
        core.fail = True
        await adapter.step()
        assert adapter.cursor() == "3" and len(adapter.store.pending("qq_owner")) == 1
        # 适配器进程重启，从持久化的位置续读，核心恢复后补送
        adapter.store.close()
        app2, _ = make_adapter(fake.url, core=core)
        core.fail = False
        fake.state.add_event("qq-local", qq_message(4, DIRECT, FRIEND, "重启后来的"))
        await app2.state.adapter.step()
        assert [e["content"][0]["text"] for e in core.events] == ["第一条", "断线时来的", "重启后来的"]
        assert app2.state.adapter.health("qq_owner").ok is True
    finally:
        restarted.stop()


@pytest.mark.asyncio
async def test_include_and_exclude_places(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning", channels=[
        {"channel_id": "qq_owner", "account": "qq-local", "include_places": [GROUP, DIRECT],
         "exclude_places": [DIRECT]},
        {"channel_id": "qq", "account": "qq"}])
    fake.state.add_event("qq-local", qq_message(1, DIRECT, FRIEND, "排除"))
    fake.state.add_event("qq-local", qq_message(2, GROUP, FRIEND, "收"))
    fake.state.add_event("qq-local", qq_message(3, "group:1004452002", FRIEND, "不在名单"))
    await app.state.adapter.step()
    assert [e["content"][0]["text"] for e in core.events] == ["收"]


@pytest.mark.asyncio
async def test_gap_is_reported_unhealthy_not_silently_reset(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    adapter.set_cursor("999")
    await adapter.step()
    assert adapter.last_error == "gap" and adapter.cursor() == "999"
    assert adapter.health("qq").ok is False


async def test_official_at_and_encoded_member_path_keep_producer_body(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    place, peer = "group:room%2Fbranch", "peer"
    message = bot_message(21, place, peer, "**demo**")
    message["metadata"] = {"segments": [
        {"rawType": 14, "markdown": "**demo**"},
        {"rawType": 1, "text": "demo"},
        {"rawType": 1, "text": "demo"},
    ]}
    fake.state.members["qq", place] = [{"id": peer, "displayName": "联系人"}]
    fake.state.add_event("qq", message)
    fake.state.events[-1]["sourceKind"] = "GROUP_AT_MESSAGE_CREATE"
    await app.state.adapter.step()
    event, = core.events
    assert event["content"] == [{"type": "text", "text": "**demo**"}]
    assert event["mentions_assistant"] and event["sender"]["display_name"] == "联系人"
    assert any(path == f"/v1/accounts/qq/conversations/{place}/members" for _, path, _ in fake.state.requests)


async def test_inner_ids_resolve_forward_and_across_pages_only_in_same_scope(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter

    def reply(mid, room=GROUP, generation="g1"):
        message = qq_message(mid, room, FRIEND, "收到")
        message["metadata"]["generation"] = generation
        message["quote"] = {"sourceInnerId": "99", "text": "记录"}
        return message

    original = qq_message(7, GROUP, FRIEND, "记录")
    original["sourceIds"]["innerId"] = "99"
    for row in (reply(8), qq_message(99, GROUP, FRIEND, "无关"), original):
        fake.state.add_event("qq-local", row)
    await adapter.step()
    assert core.events[0]["reply_to"] == "group:g1:7"
    for row in (reply(9), reply(10, "group:other"), reply(11, generation="g2")):
        fake.state.add_event("qq-local", row)
    await adapter.step()
    assert [row.get("reply_to") for row in core.events[3:]] == ["group:g1:7", None, None]
    assert "引用回复：记录" in core.events[-1]["content"][0]["text"]


async def test_revisions_are_passive_idempotent_and_not_filtered_by_original_age(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning", recent_catchup_s=0)
    adapter = app.state.adapter
    original = qq_message(7, GROUP, FRIEND, "原文")
    fake.state.add_event("qq-local", original)
    fake.state.add_event("qq-local", dict(original, metadata={**original["metadata"], "groupCard": "新名片"}),
                         "message.updated", "catchup")
    change = qq_message(7, GROUP, FRIEND, "小林，更正", mentions={"users": [OWNER]})
    fake.state.add_event("qq-local", change, "message.updated", "catchup")
    revision = fake.state.events[-1]["eventId"]
    await adapter.step()
    fake.state.add_event("qq-local", original, "message.updated", "catchup")
    fake.state.events[-1]["eventId"] = revision
    fake.state.add_event("qq-local", change, "message.updated", "catchup")
    fake.state.add_event("qq-local", original, "message.recalled", "catchup")
    await adapter.step()
    first, updated, recalled = core.events
    assert revision in updated["dedup_key"] and "小林，更正" in updated["content"][0]["text"]
    assert updated["passive_system"] and not updated.get("mentions_owner") and not updated["mentions_assistant"]
    assert updated["reply_to"] == recalled["reply_to"] == original["id"]
    assert recalled["dedup_key"] == first["dedup_key"] + ":recall"
    adapter.set_cursor("0")
    await adapter.step()
    assert len(core.events) == 3


async def test_media_change_without_text_change_emits_one_correction(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    for index, md5 in enumerate(("first", "second", "second")):
        msg = qq_message(9, GROUP, FRIEND, None, kind="image")
        msg["metadata"]["segments"][0]["md5"] = md5
        fake.state.add_event("qq-local", msg, "message.updated" if index else "message.created")
    await app.state.adapter.step()
    original, correction = core.events
    assert correction["passive_system"] and correction["reply_to"] == "group:g1:9"


async def test_group_cards_are_scoped_and_current_message_wins(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    fake.state.contacts["qq-local"] = [{"id": FRIEND, "displayName": FRIEND}]
    for mid, (room, name) in enumerate(((GROUP, "甲群"), ("group:2", "乙群"), (GROUP, "甲群")), 1):
        fake.state.members["qq-local", room] = [{"id": FRIEND, "displayName": name}]
        message = qq_message(mid, room, FRIEND, "在吗")
        if mid == 3:
            message["metadata"]["groupCard"] = "新名片"
        fake.state.add_event("qq-local", message)
    await app.state.adapter.step()
    assert [row["sender"]["display_name"] for row in core.events] == ["甲群", "乙群", "新名片"]
