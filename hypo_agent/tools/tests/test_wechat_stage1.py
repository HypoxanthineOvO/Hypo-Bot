import asyncio

import pytest

from adapters.wechat.mapping import SUMMARY_NAMES
from adapters.wechat.tests.fake_hypo_wechat import agent_message
from hypo_agent.runtime.wechat_typing import typing_turn
from hypo_agent.schema import AgentError, Label, Place, PlaceCard
from .test_contact_requests import invoke, new_delivery, owner_message, wechat
from .test_wechat_query import event_in_group, KEY, GROUP
from .test_outbox_duplicates import wechat_files


def setup_turn(ctx):
    node = ctx.nodes.director()
    node.base_labels = [Label(info_class="chitchat")]
    ctx.store.nodes.put(node)
    delivery = new_delivery(ctx, node, lambda d: [event_in_group(ctx, d)], reply_place=KEY)
    ctx.store.places.put(PlaceCard(place_key=KEY, title="项目组", kind="group", speak_policy="authorized"))
    return node, delivery


async def test_cards_and_mentions(ctx, wechat):
    _, upstream = wechat
    node, delivery = setup_turn(ctx)
    cards = {
        "link": {"title": "文章", "url": "https://example.org", "thumbnail_url": "https://example.org/i"},
        "music": {"title": "歌", "url": "https://example.org", "cover_url": "cover", "low_data_url": "low",
                  "mv_object_id": "mv", "subtype": 1},
        "contact_card": {"contact_id": "c"},
        "pat": {"user_id": "u", "reference_message_id": "m"},
        "group_note": {"text": "报名", "join_message_id": "n", "extra": '{"other":1}'},
    }
    mentions = {"all": True, "positions": [{"user_id": "u", "offset": 0}]}
    args = {"target": {"place": KEY}, "content": [{"type": "text", "text": "@小明"}] +
            [{"type": kind, kind: value} for kind, value in cards.items()], "mentions": mentions}
    sent = await invoke(ctx, node, delivery, "outbox.send", "cards", args)
    assert sent["status"] == "sent", sent
    text, link, music, contact, pat, note = upstream.send_calls
    assert text["mentions"] == {"all": True, "positions": [{"userId": "u", "offset": 0}]}
    assert link["link"]["thumbnailUrl"].endswith("/i")
    assert music["music"]["lowDataUrl"] == "low" and music["music"]["coverUrl"] == "cover"
    assert music["music"]["mvObjectId"] == "mv" and music["music"]["subtype"] == 1
    assert contact["contactCard"] == {"contactId": "c"}
    assert pat["pat"] == {"userId": "u", "referenceMessageId": "m"}
    assert note["groupNote"] == {"text": "报名", "joinMessageId": "n", "extra": '{"other":1}'}


@pytest.mark.parametrize("count", [1, 2, 3, 99, 100])
async def test_native_files_and_batch(ctx, wechat_files, active_delivery, tmp_path, count):
    upstream, target = wechat_files
    node, delivery = active_delivery

    def local(name, **kwargs):
        path = tmp_path / name
        path.write_bytes(name.encode())
        return {"type": "file", "local_path": str(path), **kwargs}

    video = local("video.mp4", video_quality="original", play_seconds=8,
                  thumbnail_path=local("cover.jpg")["local_path"])
    images = [local("i.png", image_quality="standard")] * (count - 1)
    args = {"target": target, "as_group": True,
            "content": [video, *images, local("file.mp4", as_file=True), local("audio.wav"),
                        local("voice.wav", as_voice=True, duration_ms=2000)]}
    sent = await invoke(ctx, node, delivery, "outbox.send", "media", args)
    assert sent["status"] == "sent", sent
    first, *rest = upstream.send_calls
    if 2 <= count <= 99:
        assert first["kind"] == "media_batch"
        assert first["mediaBatch"]["asSet"] is (count >= 3)
        items = first["mediaBatch"]["items"]
        assert len(items) == count and items[1]["imageQuality"] == "standard"
        first = items[0]
    else:
        assert len(rest) == count + 2 and first["path"].endswith("video.mp4")
        assert first["filename"] == "video.mp4" and first["mediaType"] == "video/mp4"
    assert first["thumbnailPath"].endswith("cover.jpg")
    assert first["kind"] == "video" and first["videoQuality"] == "original" and first["playSeconds"] == 8
    assert [r["kind"] for r in rest[-3:]] == ["file", "file", "voice"]
    assert all("media" not in call for call in upstream.send_calls)
    assert rest[-3]["filename"] == "file.mp4" and rest[-3]["mediaType"] == "video/mp4"
    assert rest[-3]["path"].endswith("file.mp4") and rest[-1]["path"].endswith("voice.wav")
    assert rest[-1]["durationMs"] == 2000
    assert rest[-1]["filename"] == "voice.wav"
    assert rest[-1]["mediaType"] in ("audio/wav", "audio/x-wav")


async def test_article_forward_recall_and_fetch(ctx, wechat):
    _, upstream = wechat
    node, delivery = setup_turn(ctx)
    event_id = delivery.events[0].id
    row = agent_message(2, GROUP, "u", "原件", direction="outgoing")
    row["sourceIds"]["serverId"] = "90071992547409931234"
    key = ("wechat", "up-2")
    upstream.details[key] = row
    upstream.articles[key] = dict(title="标题", author="作者", accountName="公众号", publishedAt="时间",
                                  url="https://example.org", markdown="# 正文")
    catalog = await invoke(ctx, node, delivery, "capability.list", "list", {"query": "wechat."})
    assert {"wechat.article", "wechat.recall", "wechat.forward"} <= {c["id"] for c in catalog["capabilities"]}

    async def run(name, **args):
        return (await invoke(ctx, node, delivery, "capability.call", name + str(args),
                             {"capability_id": "wechat." + name, "args": args}))["data"]

    article = await run("article", evt_id=event_id)
    assert article["markdown"] == "# 正文" and article["account_name"] == "公众号"
    assert await run("article", account="wechat", message_id="up-2") == article
    assert (await run("forward", target=KEY, evt_ids=[event_id], mode="combine", note="看", title="题"))["final"]
    assert upstream.actions[-1][2] == {"destination": GROUP, "messageIds": ["up-2"], "sourceThreadId": GROUP,
                                       "mode": "combine", "title": "题", "note": "看"}
    assert (await run("recall", evt_id=event_id, channel_id="wechat"))["state"] == "succeeded"
    assert upstream.actions[-1][2] == {"serverId": "90071992547409931234"}
    assert upstream.actions[0][1] and upstream.actions[0][1] != upstream.actions[1][1]
    result = await run("forward", target=GROUP, message_ids=["first", "second"], mode="separate")
    assert result["final"] and upstream.actions[-1][2]["messageIds"] == ["first", "second"]
    assert (await run("recall", message_id="sent", server_id="00000123"))["final"]
    assert upstream.actions[-1][2] == {"serverId": "00000123"}
    upstream.attachments[key] = [{"kind": "voice", "id": "silk", "variant": "encoded", "status": "available"}]
    upstream.attachment_content["wechat", "silk"] = b"sound"
    upstream.media_jobs[key] = {"id": "up-2", "status": "completed", "result": {"assetId": "silk"}}
    batch = await run("attachment.fetch", evt_id=event_id, quality="encoded")
    assert upstream.actions[-1] == ("transfer", "up-2", {"quality": "encoded"})
    assert ctx.store.files.require(batch["attachments"][0]["file_id"]).size == 5
    upstream.images["wechat", "up-2", "original"] = b"\x89PNG\r\n\x1a\nbytes"
    upstream.media_jobs[key] = {"id": "up-2", "state": "succeeded"}
    wechat[0].config.attachment_pending_retry_delays_s = []
    batch = await run("attachment.fetch", evt_id=event_id, quality="original")
    assert ctx.store.files.require(batch["attachments"][0]["file_id"]).mime == "image/png"
    assert upstream.actions[-1] == ("transfer", "up-2", {"quality": "original"})
    upstream.attachments[key][0]["status"] = "failed"
    await run("attachment.fetch", evt_id=event_id)
    assert upstream.actions[-1] == ("transfer", "up-2", {"quality": "best"})


async def test_updates_and_rich_fields(ctx, wechat):
    adapter, upstream = wechat
    row = agent_message(3, GROUP, "u", "原始消息")
    upstream.add_event("wechat", row)
    assert len(SUMMARY_NAMES) == 11
    for kind in SUMMARY_NAMES:
        summary = {"kind": kind, "title": "内容", "nested": {"key": "value"}}
        updated = dict(row, metadata={"summary": summary, "link": {"url": "https://example.org"},
                                      "mediaGroup": {"id": "set1"}})
        for _ in range(2):
            upstream.add_event("wechat", updated, type_="message.updated")
    await adapter.step()
    events = [e for e in ctx.store.events.list(limit=None) if e.reply_to == "up-3"]
    assert len(events) == 11
    for event in events:
        summary = event.metadata["summary"]
        assert SUMMARY_NAMES[summary["kind"]] in event.content[0].text
        assert event.passive_system and summary["nested"]["key"] == "value"
        assert event.metadata["mediaGroup"]["id"] == "set1" and "https://example.org" in event.content[0].text


async def test_typing_overlap_and_error(ctx, wechat):
    _, upstream = wechat
    node, delivery = setup_turn(ctx)
    with typing_turn(ctx.runtime, delivery):
        assert not ctx.runtime.typing_tasks
    delivery.reply_place = "wechat:friend"
    delivery.events = [owner_message(ctx, delivery, channel="wechat", place=Place(id="friend", kind="direct", title="友"))]
    with pytest.raises(RuntimeError):
        with typing_turn(ctx.runtime, delivery), typing_turn(ctx.runtime, delivery):
            await asyncio.gather(*ctx.runtime.typing_tasks.values())
            raise RuntimeError
    await asyncio.gather(*ctx.runtime.typing_tasks.values())
    assert upstream.actions == [("typing", "friend", {"active": active, "mode": "typing"}) for active in (True, False)]
    response = await ctx.http.put("http://adapter/wechat/v1/wechat/typing",
        headers={"Authorization": "Bearer core-assistant"},
        json={"channel_id": "wechat", "conversation_id": "friend", "active": True, "mode": "recording"})
    assert response.json()["mode"] == "recording" and response.json()["delivered"]


@pytest.mark.parametrize("lightweight", [True, False])
async def test_runtime_automatically_starts_and_stops_typing(ctx, wechat, lightweight):
    from hypo_agent.runtime.tests.test_contract import delivery, settled

    _, upstream = wechat
    node = ctx.nodes.director()
    node.base_labels = [Label(info_class="chitchat")]
    ctx.store.nodes.put(node)
    turn = delivery(ctx, node)
    turn.reply_place = "wechat:friend"
    turn.events = [owner_message(ctx, turn, channel="wechat", place=Place(id="friend", kind="direct", title="友"))]
    ctx.store.events.put(turn.events[0])
    ctx.store.places.put(PlaceCard(place_key=turn.reply_place, kind="direct", title="友", speak_policy="authorized"))
    if lightweight:
        turn.facts = {"lightweight_reply": "你好"}
    else:
        ctx.runtime.backend.script = lambda *_: [{"type": "tool_call", "data": {
            "name": "outbox.send", "arguments": {"target": {"place": "$reply_place"},
                                                  "content": [{"type": "text", "text": "你好"}]}}}]
    try:
        await ctx.runtime.deliver(turn)
        assert (await settled(ctx, ctx.runtime, turn)).status == "finished"
        await asyncio.gather(*ctx.runtime.typing_tasks.values())
        assert upstream.send_calls[0]["text"] == "你好"
        assert [body["active"] for action, _, body in upstream.actions if action == "typing"] == [True, False]
    finally:
        await ctx.runtime.stop()


@pytest.mark.parametrize("found", [False, True])
async def test_missing_photo_quote_mapping(ctx, wechat_files, wechat, active_delivery, tmp_path, found):
    upstream, target = wechat_files
    node, delivery = active_delivery
    snd_id = ctx.tools.effect_id(f"{delivery.id}:caption", "snd")
    upstream.send_sequences[f"wechat:{snd_id}:file:0"] = [{"state": "accepted", "serverMessageId": "8"}]
    if found:
        upstream.messages["wechat", "filehelper"] = [agent_message(8, "filehelper", "self", "", direction="outgoing")]
    image = tmp_path / "photo.jpg"
    image.write_bytes(b"image")
    result = await invoke(ctx, node, delivery, "outbox.send", "caption", {"target": target, "content": [
        {"type": "file", "local_path": str(image)}, {"type": "text", "text": "图注"}]})
    assert result["status"] == "sent"
    assert len(upstream.send_calls) == 2
    quote = upstream.send_calls[1].get("quote")
    assert quote == ({"messageId": "up-8", "serverId": "8"} if found else None)


@pytest.mark.parametrize("action", ["forward", "recall"])
async def test_operation_requires_send_scope(ctx, wechat, action):
    from adapters.wechat.source import SourceError
    from hypo_agent.schema import AgentError

    adapter, upstream = wechat
    node, delivery = setup_turn(ctx)
    args = ({"target": KEY, "message_ids": ["sent"]} if action == "forward"
            else {"message_id": "sent", "server_id": "123"})
    result = await invoke(ctx, node, delivery, "capability.call", action,
                          {"capability_id": "wechat." + action, "args": args})
    operation_id = result["data"]["operationId"]
    assert result["data"]["final"] and len(upstream.actions) == 1
    with pytest.raises(SourceError) as rejected:
        await adapter.source.operation_status("wechat", operation_id)
    assert rejected.value.status == 404
    sender = adapter.senders["wechat"]
    assert (await sender.operation_status("wechat", operation_id))["state"] == "succeeded"
    with pytest.raises(AgentError) as denied:
        await sender.operation_status("wechat-local", operation_id)
    assert denied.value.error.code == "forbidden"


async def test_text_without_attachments_does_not_transfer(ctx, wechat):
    _, upstream = wechat
    node, delivery = setup_turn(ctx)
    result = await invoke(ctx, node, delivery, "capability.call", "empty", {
        "capability_id": "wechat.attachment.fetch", "args": {"evt_id": delivery.events[0].id}})
    assert result["data"]["attachments"] == []
    assert not upstream.actions


@pytest.mark.parametrize("state", ["unsupported", "needs_review"])
async def test_media_terminal_failure_stops_polling(ctx, wechat, state):
    from hypo_agent.schema import AgentError

    _, upstream = wechat
    node, delivery = setup_turn(ctx)
    upstream.media_jobs["wechat", "up-2"] = {"id": "up-2", "status": state, "final": True}
    with pytest.raises(AgentError, match=state):
        await invoke(ctx, node, delivery, "capability.call", "transfer", {
            "capability_id": "wechat.attachment.fetch", "args": {"evt_id": delivery.events[0].id, "quality": "best"}})
    assert sum("/jobs/" in path for _, path, _ in upstream.requests) == 1


async def test_manager_cannot_forward_visible_event_to_owner(ctx, wechat):
    _, upstream = wechat
    ctx.config.current.gate.enforce_label_levels = True
    node = next(n for n in ctx.store.nodes.list() if n.kind == "manager")
    delivery = new_delivery(ctx, node, lambda d: [event_in_group(ctx, d)], reply_place=KEY)
    upstream.details["wechat", "up-2"] = agent_message(2, GROUP, "u", "原话")
    target = "wechat:owner"
    ctx.store.places.put(PlaceCard(place_key=target, kind="direct", title="本人", peer_person_id=ctx.owner().id))
    assert ctx.is_owner_place(target)
    with pytest.raises(AgentError) as exc:
        await invoke(ctx, node, delivery, "capability.call", "to-owner", {
            "capability_id": "wechat.forward", "args": {"target": target, "evt_ids": [delivery.events[0].id]}})
    assert exc.value.error.code == "forbidden"
    assert not upstream.actions


def test_group_note_rejects_non_string_extra():
    from pydantic import ValidationError
    from hypo_agent.schema.base import GroupNote

    with pytest.raises(ValidationError):
        GroupNote(text="报名", extra={"other": 1})
