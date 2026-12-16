from datetime import timezone
from pathlib import Path

import httpx
import pytest

from hypo_agent.schema import AgentError

from .conftest import ACCESS, SECRET


async def test_group_lifecycle_observes_places_and_never_pushes_events(application, caplog):
    caplog.set_level("INFO", logger="adapters.qqbot.service")
    async with application() as (_, adapter, delivered):
        await adapter.dispatch("GROUP_ADD_ROBOT", {
            "group_openid": "group-a", "group_name": " 测试群 ", "op_member_openid": "member-a",
        })
        await adapter.dispatch("GROUP_ADD_ROBOT", {"group_openid": "group-b", "group_name": " "})
        await adapter.dispatch("GROUP_DEL_ROBOT", {"group_openid": "group-a"})
        await adapter.dispatch("GROUP_DEL_ROBOT", {"group_openid": "invalid openid"})
        assert adapter.ledger.place_kind("group-a") == adapter.ledger.place_kind("group-b") == "group"
        assert adapter.ledger.group_name("group-a") == "测试群"
        assert adapter.ledger.group_name("group-b") == ""
        assert caplog.messages == [
            "QQ Bot 已加入群聊（group_openid=group-a, op_member_openid=member-a）",
            "QQ Bot 已加入群聊（group_openid=group-b, op_member_openid=unknown）",
            "QQ Bot 已移出群聊（group_openid=group-a）",
        ]
        with pytest.raises(AgentError) as blocked:
            adapter._destination("group-b")
        assert blocked.value.error.code == "forbidden"
        assert adapter.store.pending("qq") == []
        await adapter.push_pending()
        assert delivered == []


async def test_unallowed_message_notice_contains_only_place_not_body(application, group_message, caplog):
    caplog.set_level("INFO", logger="adapters.qqbot.service")
    async with application() as (_, adapter, delivered):
        blocked = {**group_message, "group_openid": "group-b", "content": "群聊正文不可入日志"}
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", blocked)
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", {**blocked, "id": ""})
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", {**blocked, "author": {"member_openid": "bad id"}})
        await adapter.dispatch("C2C_MESSAGE_CREATE", {
            "id": "msg-direct", "author": {"user_openid": "user-b"}, "content": "私聊正文不可入日志",
        })
        assert caplog.messages == ["忽略未放行的 QQ 群聊会话消息（place_id=group-b）",
                                   "忽略未放行的 QQ 私聊会话消息（place_id=user-b）"]
        assert blocked["content"] not in caplog.text and "私聊正文不可入日志" not in caplog.text
        assert adapter.store.pending("qq") == delivered == []


@pytest.mark.parametrize("first_event", ["GROUP_ADD_ROBOT", "GROUP_AT_MESSAGE_CREATE"])
async def test_missing_group_name_is_resolved_and_cached(application, group_message, first_event):
    requests = []

    def handler(request):
        requests.append((request.method, request.url.path))
        return httpx.Response(200, json={"data": {"group_name": "  群资料名称  "}})

    async with application(handler) as (_, adapter, delivered):
        payload = {key: value for key, value in group_message.items() if key != "group_name"}
        await adapter.dispatch(first_event, payload)
        assert adapter.ledger.place_kind("group-a") == "group"
        assert adapter.ledger.group_name("group-a") == "群资料名称"
        if first_event == "GROUP_ADD_ROBOT":
            assert adapter.store.pending("qq") == []
            await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", payload)
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", {**payload, "id": "msg-next"})
        await adapter.push_pending()
        assert [event.place.title for event in delivered] == ["群资料名称", "群资料名称"]
        assert requests == [("GET", "/v2/groups/group-a/info")]


async def test_group_info_error_keeps_inbound_event_with_opaque_title(application, group_message):
    def handler(request):
        assert request.url.path == "/v2/groups/group-a/info"
        return httpx.Response(403, json={})

    async with application(handler) as (_, adapter, delivered):
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", {**group_message, "group_name": None})
        await adapter.push_pending()
        event, = delivered
        assert event.place.title == event.place.id == "group-a"
        assert adapter.ledger.group_name("group-a") == ""


async def test_group_overlap_refidx_cache_and_core_delivery(application, group_message):
    async with application() as (_, adapter, delivered):
        plain = {**group_message, "message_scene": {}}
        await adapter.dispatch("GROUP_MESSAGE_CREATE", plain)
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", group_message)
        await adapter.dispatch("GROUP_MESSAGE_CREATE", plain)
        assert adapter.ledger.reply_context("group-a").refidx == "123456"
        assert adapter.ledger.group_name("group-a") == "测试群"
        result = await adapter.push_pending()
        assert result.accepted == ["qq:msg-a"]
        assert adapter.store.pending("qq") == []
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", group_message)
        assert adapter.store.pending("qq") == []
        event, = delivered
        assert event.dedup_key == "qq:msg-a" and event.mentions_assistant
        assert event.place.model_dump() == {"id": "group-a", "kind": "group", "title": "测试群"}
        assert event.sender.model_dump() == {"account": "member-a", "display_name": "成员甲"}
        assert event.occurred_at.astimezone(timezone.utc).hour == 0
        await adapter.dispatch("GROUP_MESSAGE_CREATE", {**plain, "id": "msg-b", "group_name": None})
        cached, = adapter.store.pending("qq")
        assert cached.place.title == "测试群"
        assert not cached.mentions_assistant


async def test_inbound_mentions_from_self_allowlists_and_dm(application, group_message):
    async with application() as (_, adapter, _):
        for index, (content, mentions) in enumerate([
            ("!ask issue", []), ("regular", [{"id": "discovered-bot"}]), ("<@member-bot> hi", []),
        ]):
            payload = {**group_message, "id": f"mention-{index}", "content": content, "mentions": mentions}
            await adapter.dispatch("GROUP_MESSAGE_CREATE", payload, "discovered-bot")
        for index, author in enumerate([
            {"member_openid": "configured-bot"}, {"member_openid": "member-bot"},
            {"member_openid": "someone", "bot": True}, {"member_openid": "discovered-bot"},
        ]):
            await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", {**group_message, "id": f"self-{index}",
                                                              "author": author}, "discovered-bot")
        direct = {"id": "private", "author": {"user_openid": "user-a", "nickname": "甲"},
                  "content": "私聊", "timestamp": "bad"}
        await adapter.dispatch("C2C_MESSAGE_CREATE", direct)
        await adapter.dispatch("C2C_MESSAGE_CREATE", {**direct, "id": "blocked", "author": {"user_openid": "user-b"}})
        await adapter.dispatch("GROUP_MESSAGE_CREATE", {**group_message, "group_openid": "group-b"})
        events = adapter.store.pending("qq")
        assert len(events) == 8
        assert all(event.mentions_assistant for event in events if event.place.kind == "group")
        private, = [event for event in events if event.place.kind == "direct"]
        assert not private.mentions_assistant
        assert [event.from_self for event in events] == [False] * 3 + [True, True, False, True, False]
        assert adapter.ledger.reply_context("group-a").message_id == "self-2"
        assert events[-1].place.model_dump() == {"id": "user-a", "kind": "direct", "title": "甲"}
        assert events[-1].sender.account == "user-a"
        assert events[-1].occurred_at.tzinfo == timezone.utc


async def test_inbound_cdn_attachment_and_metadata_fallback(application, group_message):
    def handler(request):
        assert request.method == "GET" and request.headers["host"] == "gchat.qpic.cn"
        assert "Authorization" not in request.headers
        return httpx.Response(200, content=b"mock-image")

    async with application(handler) as (_, adapter, delivered):
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", {
            **group_message,
            "content": "",
            "attachments": [
                {"filename": "../test.png", "content_type": "image/png", "url": "//gchat.qpic.cn/file"},
                {"filename": "record.amr", "content_type": "audio/amr", "size": 42,
                 "url": "https://gchat.qpic.cn.example/file?token=do-not-persist"},
            ],
        })
        await adapter.push_pending()
        event, = delivered
        image, fallback = event.content
        assert image.type == "image" and image.name == "test.png" and image.size == 10
        assert Path(image.path).parts[0] == "qq"
        assert (adapter.root / image.path).read_bytes() == b"mock-image"
        assert fallback.type == "text" and "record.amr" in fallback.text and "42" in fallback.text
        assert "do-not-persist" not in event.model_dump_json()


async def test_retry_only_upgrades_mention_after_unknown_ack(application, group_message):
    calls = 0

    def core_hook(batch):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(500, json={"upstream": ACCESS})
        return httpx.Response(200, json={"accepted": [batch[0].dedup_key]})

    async with application(core_hook=core_hook) as (_, adapter, submitted):
        await adapter.dispatch("GROUP_MESSAGE_CREATE", group_message)
        with pytest.raises(AgentError) as error:
            await adapter.push_pending()
        assert ACCESS not in str(error.value) and SECRET not in str(error.value)
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", group_message)
        with pytest.raises(AgentError) as cooling:
            await adapter.push_pending()
        assert cooling.value.error.retry_after_s > 0 and len(submitted) == 1
        adapter.pusher.next_allowed_at["qq"] = 0
        await adapter.push_pending()
        assert not submitted[0].mentions_assistant
        assert submitted[0].model_copy(update={"mentions_assistant": True}) == submitted[1]
        assert adapter.store.pending("qq") == []


async def test_late_at_after_core_ack_survives_restart(application, group_message):
    async with application() as (_, adapter, submitted):
        await adapter.dispatch("GROUP_MESSAGE_CREATE", group_message)
        await adapter.push_pending()
        assert [event.mentions_assistant for event in submitted] == [False]
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", group_message)

    async with application() as (_, adapter, submitted):
        await adapter.push_pending()
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", group_message)
        assert [event.mentions_assistant for event in submitted] == [True]
        assert not adapter.store.pending("qq")


async def test_cards_nested_elements_and_quoted_message_indices(application, group_message):
    import json

    async with application() as (_, adapter, events):
        card = {"prompt": "邀请", "meta": {"detail": {"title": "会议", "source": "日历",
                                                         "jumpUrl": "https://example.org"}}}
        await adapter.dispatch("GROUP_MESSAGE_CREATE", {
            **group_message, "content": "", "ark_data": json.dumps(card),
        })
        await adapter.dispatch("GROUP_MESSAGE_CREATE", {
            **group_message, "content": "", "id": "nested", "msg_idx": "2",
            "msg_elements": [{"msg_elements": [{"ark_data": card}, {"content": "看这里"}]}],
        })
        await adapter.dispatch("GROUP_MESSAGE_CREATE", {
            **group_message, "id": "quote", "message_type": 103, "msg_idx": "3",
            "msg_elements": [{"msg_idx": "2", "content": "旧正文"}],
        })
        await adapter.dispatch("GROUP_MESSAGE_CREATE", {
            **group_message, "id": "placeholder", "content": "", "msg_elements": [{"type": "face"}],
        })
        await adapter.push_pending()
        assert len(events) == 4
        for event in events[:2]:
            assert all(value in event.content[0].text for value in ("邀请", "会议", "日历", "https://example.org"))
        assert "看这里" in events[1].content[0].text
        assert events[2].reply_to == "nested" and events[2].content[0].text == "你好"
        assert "face" in events[3].content[0].text


async def test_voice_enum_wav_asr_and_group_mention_semantics(application, group_message):
    def handler(request):
        assert request.url.path in ("/voice", "/wav")
        return httpx.Response(200, content=b"wav")

    async with application(handler) as (_, adapter, events):
        await adapter.dispatch("GROUP_MESSAGE_CREATE", {
            **group_message, "content": "", "author": {"id": "other-bot", "bot": True,
                "member_openid": "member-a", "member_nickname": "群昵称", "username": "用户名"},
            "mentions": [{"is_you": True}],
            "msg_elements": [{"attachments": [
                {"content_type": "voice", "url": "gchat.qpic.cn/voice"},
                {"content_type": "voice", "url": "gchat.qpic.cn/unused", "voice_wav_url": "gchat.qpic.cn/wav",
                 "asr_refer_text": "参考转写"},
            ]}],
        }, "self")
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", {
            **group_message, "id": "all", "mentions": [{"scope": "all"}],
            "author": {"member_openid": "other", "id": "self"},
        }, "self")
        await adapter.push_pending()
        voice, everyone = events
        assert voice.mentions_assistant and not voice.from_self and voice.sender.display_name == "群昵称"
        assert [p.type for p in voice.content] == ["text", "voice", "voice"]
        assert voice.content[0].text == "参考转写" and voice.content[2].mime == "audio/wav"
        assert everyone.from_self and not everyone.mentions_assistant
        assert "@全体成员" in everyone.content[0].text


async def test_late_media_only_once_after_ack_and_restart(application, group_message):
    requests = []

    def handler(request):
        requests.append(request.url.path)
        return httpx.Response(200, content=request.url.path.encode())

    one = {"filename": "a.png", "url": "https://gchat.qpic.cn/1?sign=test"}
    two = {"filename": "b.png", "url": "https://gchat.qpic.cn/2"}
    async with application(handler) as (_, adapter, events):
        await adapter.dispatch("GROUP_MESSAGE_CREATE", {**group_message, "attachments": [one]})
        await adapter.push_pending()
        assert len(events) == 1
    async with application(handler) as (_, adapter, events):
        for _ in range(2):
            await adapter.dispatch("GROUP_MESSAGE_CREATE", {**group_message, "attachments": [one, two]})
            await adapter.push_pending()
        extra, = events
        assert extra.reply_to == "msg-a" and extra.dedup_key != "qq:msg-a"
        assert [p.name for p in extra.content] == ["b.png"]
        assert "你好" not in extra.model_dump_json()
    assert requests == ["/1", "/2"]


async def test_group_name_backoff_and_refresh_keeps_cached_name(application, group_message):
    requests = []

    def handler(request):
        requests.append(request.url.path)
        if len(requests) in {1, 3}:
            return httpx.Response(429)
        return httpx.Response(200, json={"group_name": f"group-{len(requests)}"})

    async with application(handler, options={"group_name_ttl_s": 300}) as (_, adapter, events):
        for idx, seconds in enumerate([0, 59, 60, 359, 360, 419, 420]):
            adapter.clock = lambda: seconds
            await adapter.dispatch("GROUP_MESSAGE_CREATE", {**group_message, "id": str(idx), "group_name": None})
        await adapter.push_pending()
        assert [e.place.title for e in events] == ["group-a"] * 2 + ["group-2"] * 4 + ["group-4"]
        assert len(requests) == 4
        await adapter.dispatch("GROUP_DEL_ROBOT", {"group_openid": "group-a"})
        with pytest.raises(AgentError):
            adapter._destination("group-a")
        assert adapter.ledger.reply_context("group-a") is None
