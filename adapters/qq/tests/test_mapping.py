import pytest

from adapters.qq.config import ChannelBinding
from adapters.qq.mapping import ELEMENT_TYPES, text_of, to_raw_event
from hypo_agent.config.models import Channel


def message_of(*segments, **message):
    return {"metadata": {"segments": list(segments)}, **message}


def map_event(message, *, seen_from="assistant"):
    binding = ChannelBinding(channel_id="qq", account="local", owner_accounts=["owner"], owner_names=["小林", "Ann"],
                             assistant_accounts=["assistant"], assistant_names=["小助", "Bot"])
    channel = Channel(id="qq", endpoint="http://example.test", token="fixture", seen_from=seen_from,
                      self_account=seen_from)
    payload = {"id": "1", "conversationId": "group:project", "senderId": "peer", "direction": "in",
               "timestamp": "2026-11-22T01:00:00+00:00", **message}
    return to_raw_event(binding, channel, payload, place_title="项目群", sender_name="发言人", place_kind="group")


@pytest.mark.parametrize("raw_type,fields,expected", [
    (1, {"text": "正文"}, "正文"),
    (2, {}, "[图片]"),
    (3, {"name": "作业.zip"}, "[文件：作业.zip]"),
    (4, {}, "[语音]"),
    (5, {}, "[视频]"),
    (6, {}, "[表情]"),
    (7, {}, "[引用回复]"),
    (8, {}, "[系统提示]"),
    (9, {}, "[红包]"),
    (10, {}, "[卡片/链接消息]"),
    (11, {"faceText": "[微笑]"}, "[表情：微笑]"),
    (14, {"text": "**加粗**"}, "**加粗**"),
    (16, {}, "[聊天记录]"),
    (17, {}, ""),
    (21, {}, "[直播/通话卡片]"),
    (99, {}, "[QQ消息]"),
])
def test_reader_raw_types(raw_type, fields, expected):
    assert text_of(message_of({"rawType": raw_type, **fields}, kind="unknown")) == expected
    assert text_of({"rawType": raw_type, **fields}) == expected


@pytest.mark.parametrize("message,expected", [
    ({"kind": "text", "text": "  原样\n正文  "}, "  原样\n正文  "),
    ({"kind": "sticker", "text": "[微笑]"}, "[表情：微笑]"),
    ({"kind": "image", "text": "说明"}, "[图片：说明]"),
    ({"kind": "file", "text": "其他", "metadata": {"app": {"filename": "作业.pdf"},
        "segments": [{"kind": "file", "name": "备用.pdf"}]}}, "[文件：作业.pdf]"),
    ({"kind": "file"}, "[文件]"),
    ({"kind": "location"}, "[位置]"),
    ({"kind": "unsupported"}, "[暂不支持的消息]"),
    ({"kind": "link", "text": " https://example.test "}, " https://example.test "),
    ({"kind": "link"}, "[卡片/链接消息]"),
    ({"kind": "text", "rawType": 14}, "[Markdown消息]"),
    ({"kind": "unknown", "rawType": 99, "text": "  可读的正文  "}, "  可读的正文  "),
    ({"rawType": 99, "text": " "}, "[QQ消息]"),
    ({}, "[QQ消息]"),
])
def test_legacy_messages_and_fallback(message, expected):
    assert text_of(message) == expected


@pytest.mark.parametrize("direction,expected", [
    ("out", "[系统提示：已接收文件 小林-作业.zip]"),
    ("outgoing", "[系统提示：已接收文件 小林-作业.zip]"),
    ("in", "[系统提示：对方已接收文件 小林-作业.zip]"),
    ("system", "[系统提示：对方已接收文件 小林-作业.zip]"),
])
def test_gray_tip_receipt_uses_direction_and_filename(direction, expected):
    part = {"elementType": "gray_tip", "mediaSubtype": 10, "name": "小林-作业.zip"}
    assert text_of(message_of(part, direction=direction, text="回执")) == expected


@pytest.mark.parametrize("message,expected", [
    (message_of({"rawType": 8, "mediaSubtype": 10}), "[系统提示]"),
    (message_of({"rawType": 8, "grayTipText": " 群名已修改 "}), "[系统提示：群名已修改]"),
    (message_of({"elementType": "gray_tip", "extraTexts": [" 甲 ", "", "乙", "甲"]}), "[系统提示：甲；乙]"),
    (message_of({"rawType": 8, "grayTipText": "甲", "extraTexts": ["甲", "乙"]}), "[系统提示：甲；乙]"),
    ({"kind": "system", "text": " 对方已接收 "}, "[系统提示：对方已接收]"),
    ({"kind": "system", "text": " [系统提示：对方已接收] "}, "[系统提示：对方已接收]"),
    ({"kind": "system", "text": "[系统提示：a] [b]"}, "[系统提示：[系统提示：a] [b]]"),
    ({"kind": "system", "text": "[系统提示：附件 [[终版]].zip 和 []]"}, "[系统提示：附件 [[终版]].zip 和 []]"),
    ({"kind": "system", "text": " 对方已接收\n作业.zip "}, "[系统提示：对方已接收 作业.zip]"),
    ({"kind": "recall"}, "[撤回了一条消息]"),
    ({"kind": "recall", "text": "  [撤回了一条消息]  "}, "[撤回了一条消息]"),
    ({"kind": "recall", "text": "[系统提示：小林撤回了一条消息]"}, "[系统提示：小林撤回了一条消息]"),
    ({"text": "张三撤回了一条消息", "metadata": {"systemEvent": "recall"}}, "[系统提示：张三撤回了一条消息]"),
    (message_of({"rawType": 8}, {"rawType": 1, "text": "正常发言"}, rawType=8), "正常发言"),
])
def test_system_and_recall_text(message, expected):
    assert text_of(message) == expected


@pytest.mark.parametrize("part", [
    *({"rawType": raw_type} for raw_type in ELEMENT_TYPES if raw_type not in {7, 8, 9}),
    *({"kind": kind} for kind in ("text", "image", "file", "voice", "video", "sticker", "link")),
])
def test_older_reader_system_kind_does_not_hide_normal_segments(part):
    raw = map_event(message_of({"rawType": 8}, part, kind="system", direction="system", text="正文"))
    assert raw.passive_system is False
    assert raw.sender.account == "peer"
    assert not raw.content[0].text.startswith("[系统提示")


def test_system_file_receipt_uses_raw_direction_and_system_sender():
    part = {"rawType": 8, "mediaSubtype": 10, "name": "[[终版]].zip"}
    raw = map_event({"direction": "system", "kind": "system", "metadata": {"rawDirection": "OUT", "segments": [part]}})
    assert raw.content[0].text == "[系统提示：已接收文件 [[终版]].zip]"
    assert raw.sender.model_dump() == {"account": "system", "display_name": "系统提示"}
    assert raw.passive_system and not raw.from_self


def test_recall_has_separate_dedup_key():
    original = map_event({"kind": "text", "text": "原始正文"})
    recall = map_event({"metadata": {"systemEvent": "recall"}})
    assert original.dedup_key == "qq:1"
    assert recall.dedup_key == "qq:1:recall"
    assert recall.passive_system and recall.content[0].text == "[撤回了一条消息]"


def test_forward_summary_wins_over_ark_and_keeps_all_previews():
    forward = {"title": " 群聊的聊天记录 ", "summary": "转发了 5 条消息",
               "previews": ["甲：一", "乙：二", "", "甲：三", "乙：四", "甲：五"]}
    message = message_of({"ark": {"title": "只作为封面"}}, {"forward": forward}, kind="link", text="原始摘要")
    assert text_of(message) == "[聊天记录：群聊的聊天记录；转发了 5 条消息；甲：一；乙：二；甲：三；乙：四；甲：五]"


@pytest.mark.parametrize("message,expected", [
    (message_of({"elementType": "forward", "forward": {"summary": "两条消息"}}), "[聊天记录：聊天记录；两条消息]"),
    (message_of({"elementType": "forward"}, text="  一段聊天  "), "[聊天记录：一段聊天]"),
    (message_of({"elementType": "forward"}), "[聊天记录]"),
    (message_of({"elementType": "ark", "ark": {"title": " 标题 ", "desc": "标题", "prompt": "省略",
        "url": "https://example.test"}}, text="未格式化"), "[卡片：标题；https://example.test]"),
    (message_of({"ark": {"desc": "卡片摘要", "prompt": "省略"}}), "[卡片：卡片摘要]"),
    (message_of({"ark": {"prompt": " 卡片预览 ", "url": "https://example.test"}}), "[卡片：卡片预览；https://example.test]"),
    (message_of({"elementType": "ark"}, text="卡片正文"), "卡片正文"),
    (message_of({"elementType": "ark"}), "[卡片/链接消息]"),
])
def test_cards(message, expected):
    assert text_of(message) == expected


@pytest.mark.parametrize("attachment,kind,summary", [
    ({"rawType": 10, "ark": {"title": "周报链接"}}, "link", "[卡片：周报链接]"),
    ({"rawType": 16, "forward": {"title": "会议记录"}}, "link", "[聊天记录：会议记录]"),
    ({"rawType": 3, "name": "周报.pdf"}, "file", "[文件：周报.pdf]"),
    ({"rawType": 2}, "image", "[图片]"),
])
def test_mixed_text_and_attachment_keep_summary_and_mentions(attachment, kind, summary):
    message = message_of(attachment, {"rawType": 14, "text": "小林请看"},
                         kind=kind, text="小助也请看")
    raw = map_event(message)
    assert raw.content[0].text == f"{summary}\n小林请看"
    assert raw.mentions_owner and raw.mentions_assistant


def test_mixed_ark_does_not_duplicate_text_from_card_summary():
    ark = {"rawType": 10, "ark": {"title": "周报链接", "desc": "本周进展"}}
    message = message_of({"rawType": 1, "text": "周报链接"}, {"rawType": 1, "text": "请审核"},
                         ark, kind="link", text="周报链接请审核\n周报链接\n本周进展")
    assert text_of(message) == "请审核\n[卡片：周报链接；本周进展]"


def test_mixed_named_files_keep_their_individual_summaries():
    message = message_of({"rawType": 1, "text": "请查收"}, {"rawType": 3, "name": "周报.pdf"},
                         {"rawType": 3, "name": "资料.zip"}, kind="file")
    message["metadata"]["app"] = {"filename": "周报.pdf"}
    assert text_of(message) == "请查收\n[文件：周报.pdf]\n[文件：资料.zip]"


@pytest.mark.parametrize("text,expected", [
    ("https://example.test/Ann/小林/Bot", (False, False)),
    ("https://example.test/path?name=Ann", (False, False)),
    ("JoAnn and robot are here", (False, False)),
    ("ann@example.test and bot-test", (False, False)),
    ("请 ＡＮＮ 和 @ＢＯＴ 看看", (True, True)),
])
def test_mentions_match_normalized_names_outside_urls_and_ascii_words(text, expected):
    raw = map_event({"kind": "text", "text": text})
    assert (raw.mentions_owner, raw.mentions_assistant) == expected


def test_mentions_uids_and_owner_sender_suppression():
    message = {"kind": "text", "text": "看下", "mentions": {"uids": ["owner", "assistant"]}}
    assert map_event(message).mentions_owner
    raw = map_event({**message, "senderId": "owner", "text": "小林和小助看下"})
    assert not raw.mentions_owner and raw.mentions_assistant and not raw.from_self


def test_owner_view_does_not_treat_official_bot_echo_as_a_mention():
    binding = ChannelBinding(channel_id="qq_owner", account="local", owner_names=["小林"],
                             assistant_accounts=["1000000000"], assistant_names=["MyAssistant"])
    channel = Channel(id="qq_owner", endpoint="http://example.test", token="fixture",
                      seen_from="owner", self_account="owner")
    message = {"id": "1", "conversationId": "group:project", "senderId": "1000000000", "direction": "in",
               "timestamp": "2026-11-22T01:00:00+00:00", "kind": "text",
               "text": "@MyAssistant 和 @小林", "mentions": {"userIds": ["1000000000", "owner"]}}
    raw = to_raw_event(binding, channel, message, place_title="项目群", sender_name="MyAssistant",
                       place_kind="group")
    assert not raw.mentions_assistant and not raw.mentions_owner
    assert raw.mentions_owner_explicit is None and not raw.from_self


@pytest.mark.parametrize("part,prefix", [
    ({"ark": {"title": "字" * 600}}, "[卡片："),
    ({"elementType": "forward", "forward": {"summary": "字" * 600}}, "[聊天记录："),
    ({"elementType": "forward", "text": "字" * 600}, "[聊天记录："),
])
def test_card_summary_keeps_full_content(part, prefix):
    rendered = text_of(message_of(part))
    assert rendered.startswith(prefix) and rendered.endswith("]")
    assert "字" * 600 in rendered and "已截断" not in rendered


def test_card_summary_anti_abuse_cap_is_marked():
    rendered = text_of(message_of({"elementType": "forward", "text": "字" * 30000}))
    assert "[已截断，原文 30000 字" in rendered and len(rendered) <= 20100


@pytest.mark.parametrize("element,label", [
    ("red_packet", "红包"), ("markdown_button", "交互卡片"), ("live", "直播/通话卡片"), ("reply", "引用回复"),
])
def test_element_details(element, label):
    part = {"elementType": element, "extraTexts": [" 甲 ", "", "乙", "甲"]}
    assert text_of(message_of(part)) == f"[{label}：甲；乙]"
    expected = " 正文 \n[引用回复：甲；乙]" if element == "reply" else f"[{label}：正文]"
    assert text_of(message_of(part, text=" 正文 ")) == expected


@pytest.mark.parametrize("part,expected", [
    ({"rawType": 1, "text": "我的回复"}, "我的回复"),
    ({"rawType": 2}, "[图片]"),
    ({"kind": "file", "name": "回复附件.zip"}, "[文件：回复附件.zip]"),
])
def test_reply_does_not_replace_primary_segment(part, expected):
    assert text_of(message_of({"elementType": "reply", "text": "引用原文"}, part, rawType=7)) == (
        f"{expected}\n[引用回复：引用原文]")


def test_reply_ref_uses_quote_or_reply_segment_even_with_regular_body():
    raw = map_event(message_of({"elementType": "reply", "reply": {"messageId": "old-1", "text": "@小助 被引用"}},
                              {"kind": "text", "text": "实际回复"}, text="@小助 被引用实际回复"))
    assert raw.reply_to == "old-1"
    assert raw.content[0].text == "实际回复\n[引用回复：@小助 被引用]"
    assert not raw.mentions_assistant
    raw = map_event({"kind": "text", "text": "知道了", "quote": {"sourceInnerId": 123}})
    assert raw.reply_to is None and raw.content[0].text == "知道了"


def test_group_quote_targeting_assistant_marks_mentions_assistant():
    assert map_event({"kind": "text", "text": "改吧", "quote": {"messageId": "m1", "senderId": "assistant"}}).mentions_assistant
    assert map_event(message_of({"elementType": "reply", "reply": {"messageId": "m2", "senderUin": "assistant"}},
                                {"kind": "text", "text": "同意"})).mentions_assistant
    assert map_event({"kind": "text", "text": "继续", "quote": {"messageId": "m3", "direction": "outgoing"}}).mentions_assistant
    assert not map_event({"kind": "text", "text": "同意", "quote": {"messageId": "m4", "senderId": "other"}}).mentions_assistant
    assert not map_event({"senderId": "assistant", "direction": "out", "kind": "text", "text": "自引",
                          "quote": {"messageId": "m5", "senderId": "assistant"}}).mentions_assistant


@pytest.mark.parametrize("notice", [
    {"kind": "system", "text": "小林与小助的文件已接收"},
    {"kind": "recall", "text": "小林撤回了一条消息"},
    {"text": "小林撤回了一条消息", "metadata": {"systemEvent": "recall"}},
    message_of({"rawType": 8, "mediaSubtype": 10, "name": "小林-小助-作业.zip"}),
    {"direction": "system", "text": "小林撤回了一条消息"},
])
@pytest.mark.parametrize("seen_from", ["owner", "assistant"])
def test_system_notices_cannot_be_self_messages_or_mentions(notice, seen_from):
    binding = ChannelBinding(channel_id="qq", account="local", owner_accounts=["owner"], owner_names=["小林"],
                             assistant_accounts=["assistant"], assistant_names=["小助"])
    channel = Channel(id="qq", endpoint="http://example.test", token="fixture", seen_from=seen_from,
                      self_account=seen_from)
    message = {"id": "1", "conversationId": "c2c:peer", "senderId": seen_from, "direction": "out",
               "timestamp": "2026-11-22T01:00:00+00:00",
               "mentions": {"users": ["owner"], "userIds": ["assistant"], "self": True}, **notice}

    raw = to_raw_event(binding, channel, message, place_title="私聊", sender_name="小林", place_kind="direct")

    assert raw.content[0].text.startswith("[系统提示：")
    assert raw.from_self is raw.mentions_owner is raw.mentions_assistant is False
    assert raw.passive_system and raw.sender.account == "system"


def test_owner_outgoing_group_text_normalizes_sender_uid():
    text = "[系统提示：这是我输入的]"
    raw = map_event({"senderId": "u_owner_group_uid", "direction": "out", "kind": "text", "text": text},
                    seen_from="owner")
    assert raw.from_self and raw.sender.account == "owner" and raw.content[0].text == text
    assert raw.passive_system is False and "passive_system" not in raw.model_dump(mode="json")


@pytest.mark.parametrize("part,expected", [
    ({"rawType": 2, "summary": "[收到]"}, "[动画表情：收到]"),
    ({"rawType": 2, "summary": "[动画表情]", "name": "cache.jpg"}, "[动画表情]"),
    ({"rawType": 2, "mediaSubtype": 7, "faceText": "[思考]"}, "[动画表情：思考]"),
    ({"rawType": 2, "summary": "[图片]", "extraTexts": ["截图"]}, "[图片：截图]"),
    ({"rawType": 6, "faceText": "/捂脸"}, "[表情：捂脸]"),
    ({"rawType": 11, "faceText": "[OK]"}, "[表情：OK]"),
    ({"rawType": 15, "summary": "[好的]"}, "[表情：好的]"),
    ({"rawType": 15, "faceIndex": 42}, "[表情 #42]"),
    ({"rawType": 4, "duration": 5, "summary": "转写内容"}, "[语音 5秒：转写内容]"),
    ({"rawType": 5, "duration": 12}, "[视频 12秒]"),
    ({"rawType": 12}, "[礼物]"),
    ({"rawType": 13, "summary": "XML 摘要"}, "XML 摘要"),
    ({"rawType": 13, "forward": {"title": "群聊", "previews": ["甲：消息"]}}, "[聊天记录：群聊；甲：消息]"),
    ({"rawType": 13, "ark": {"title": "链接"}}, "[卡片：链接]"),
    ({"rawType": 18}, "[通话记录]"),
    ({"rawType": 26, "location": {"name": "张江", "address": "上海"}}, "[位置：张江；上海]"),
    ({"rawType": 1024, "kind": [], "text": {}, "title": "新版标题", "extraTexts": ["更多"]},
     "新版标题；更多"),
])
def test_rich_element_fields(part, expected):
    assert text_of(message_of(part)) == expected


def test_markdown_and_buttons_keep_markdown_and_meaningful_labels():
    markdown = "    code\n\n# 标题\n\n**保留格式**"
    part = {"rawType": 14, "markdown": markdown, "text": "压平的正文"}
    empty_buttons = {"rawType": 17}
    buttons = {"rawType": 17, "keyboard": {"content": {"rows": [{"buttons": [
        {"render_data": {"label": "继续"}}]}]}}}
    assert text_of(message_of(part, empty_buttons)) == markdown
    assert text_of(message_of(part, buttons)) == markdown + "\n[交互卡片：继续]"
    assert text_of(message_of({"rawType": 14}, empty_buttons, text=markdown)) == markdown


def test_repeated_media_stays_in_order_and_element_id_is_never_a_message():
    raw = map_event(message_of({"rawType": 7, "id": 987, "text": "原文"}, {"rawType": 2},
                               {"rawType": 1, "text": "看这里"}, {"rawType": 2}))
    assert raw.reply_to is None
    assert raw.content[0].text == "[图片]\n看这里\n[图片]\n[引用回复：原文]"


@pytest.mark.parametrize("mixed", [False, True])
async def test_owner_view_echo_is_audit_only(ctx, mixed):
    from hypo_agent.schema import RawEvent
    from hypo_agent.shared.provenance import _direct_identify
    from hypo_agent.switchboard.tests.helpers import mock_effects, pump

    mock_effects(ctx)
    ctx.config.current.channels.channels.append(Channel(
        id="qq", endpoint="http://example.test", token="fixture", seen_from="owner", self_account="owner"))

    def inbound(mid, sender, text):
        raw = map_event({"id": mid, "senderId": sender, "kind": "text", "text": text,
                         "timestamp": ctx.now().isoformat()}, seen_from="owner")
        return RawEvent.model_validate_json(raw.model_dump_json())

    messages = [inbound("echo", "assistant", "太棒了！")]
    if mixed:
        messages.append(inbound("peer", "peer", "@小助 帮我看看项目进展？"))
    echo, *others = await ctx.inbox.accept("qq", messages)
    saved = ctx.store.events.require(echo.id)
    assert saved.metadata["from_assistant"] is True and saved.from_self is False
    assert not _direct_identify(ctx, saved)[1]
    assert saved.disposition == "ignored"
    assert ctx.store.batches.require(saved.bat_id).status == "done"
    ctx.runtime.deliver.assert_not_awaited()
    if mixed:
        peer, = others
        batch = ctx.store.batches.require(peer.bat_id)
        assert batch.event_ids == [peer.id] and peer.disposition == "accepted"
        # 模拟合并恢复后回显落到同一批次末尾，仍只派送群友的问题。
        batch.event_ids.append(saved.id)
        ctx.store.batches.put(batch)
        if batch.status == "open":
            ctx.switchboard.close(batch, "window")
        await pump(ctx, ctx.store.batches.require(batch.id))
        ctx.runtime.deliver.assert_awaited_once()
        assert [e.id for e in ctx.runtime.deliver.await_args.args[0].events] == [peer.id]


def test_assistant_numeric_mentions_and_self_echo():
    binding = ChannelBinding(channel_id="qq", account="qq-small", assistant_names=["HYX 的小助理"])
    channel = Channel(id="qq", endpoint="http://adapter/qq", token="fixture", seen_from="assistant",
                      self_account="12345")

    def mapped(**kwargs):
        payload = {"id": "milky:1", "conversationId": "group:123", "senderId": "42", "text": "你好",
                   "timestamp": "2026-11-22T01:00:00+00:00", **kwargs}
        return to_raw_event(binding, channel, payload, place_title="群聊", sender_name="成员", place_kind="group")

    assert mapped(senderId="12345").from_self
    assert mapped(mentions={"users": [12345]}).mentions_assistant
    assert mapped(quote={"senderId": "12345"}).mentions_assistant
    assert mapped(text="HYX 的小助理 在吗").mentions_assistant
    assert not mapped(mentions={"all": True, "self": True}).mentions_assistant
