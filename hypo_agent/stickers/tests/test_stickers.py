import asyncio
from io import BytesIO
import json
from pathlib import Path

import httpx
import pytest
import yaml
from PIL import Image
from pydantic import ValidationError

from hypo_agent.inbox.media import STICKER_ATTACHMENT
from hypo_agent.judge.decisions import build_request
from hypo_agent.schema import (AdapterCapabilities, AdapterSend, AgentError, Delivery, DeliveryPerson, JudgeResult,
    OutboxSendArgs, PlaceCard, RawEvent, SendContent, ToolInvocation, new_id)
from hypo_agent.stickers import _candidate_description
from hypo_agent.stickers.catalog import Sticker
from hypo_agent.stickers.settings import StickerSettings, allowed, place_scopes


LAB = "sim_wechat:lab@chatroom"
FAMILY = "sim_wechat:family@chatroom"
FORMAL = "sim_wechat:ta@chatroom"
def sample_gif(color):
    output = BytesIO()
    Image.new("RGB", (1, 1), color).save(output, format="GIF")
    return output.getvalue()


GIF = sample_gif("red")


def saved(id_, scopes, *, literal="一台过热的电脑", usage_note="想半天还是卡住了"):
    return Sticker(id=id_, creator="saved", source={"kind": "saved", "stickerId": id_},
                   scopes=scopes, literal=literal, usage_note=usage_note)


def add_stickers(ctx, *items):
    with ctx.stickers.catalog().edit() as stickers:
        stickers.extend(items)


def add_places(ctx):
    for key, title in [(LAB, "实验室同学"), (FAMILY, "家庭闲聊"), (FORMAL, "正式助教群")]:
        ctx.store.places.put(PlaceCard(place_key=key, title=title, kind="group", speak_policy="authorized",
                                      mention_followup_tier="high" if key == FORMAL else None))


def set_settings(ctx, **options):
    (ctx.config.directory / "stickers.yaml").write_text(yaml.safe_dump(options), encoding="utf-8")


def delivery_in(ctx, route, *, owner=False):
    director = ctx.nodes.director()
    person = ctx.owner() if owner else None
    delivery = Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=director.id,
        events=[], expect="reply", reply_place=route, status="submitted",
        person=DeliveryPerson(person_id=person.id, name=person.name, level=4) if person else None)
    ctx.store.deliveries.put(delivery)
    return delivery


async def tool(ctx, delivery, name, call_id, arguments):
    return await ctx.tools.invoke(delivery.node_id, ToolInvocation(dlv_id=delivery.id, tool_call_id=call_id,
        name=name, arguments=arguments))


async def send(ctx, delivery, call_id, *parts):
    return await tool(ctx, delivery, "outbox.send", call_id,
                      {"target": {"place": delivery.reply_place}, "content": parts})


def test_sticker_sources_are_exclusive_and_text_wire_is_unchanged():
    request = {"target": {"place": LAB}}
    for part in ({}, {"sticker_id": "lab", "local_path": "/tmp/lab.gif"},
                 {"source": {"kind": "pack", "stickerId": "unbound"}},
                 {"local_path": "relative.gif"}, {"file_id": "fil_abc"}):
        with pytest.raises(ValidationError):
            OutboxSendArgs.model_validate({**request, "content": [{"type": "sticker", **part}]})
    assert SendContent(type="text", text="你好").model_dump() == {
        "type": "text", "text": "你好", "file_id": None,
    }
    assert AdapterSend(snd_id="old", place_id="lab", content=[{"type": "text", "text": "你好"}]).model_dump() == {
        "snd_id": "old", "place_id": "lab", "topic": None,
        "content": [{"type": "text", "text": "你好", "file_id": None}],
    }


def test_hard_screening_and_usage_note_position(ctx):
    add_places(ctx)
    settings = StickerSettings(circles={"team_group": ["lab@chatroom"], "family": [FAMILY]})
    lab = saved("lab", ["team_group", "global"])
    add_stickers(ctx, lab, saved("family", ["family"]), saved("global", ["global"]),
                 saved("lab-exact", [LAB]), saved("no-caption", ["global"], literal="", usage_note=""))
    assert [item.id for item in ctx.stickers.screening(LAB, settings)] == ["lab", "global", "lab-exact"]
    assert [item.id for item in ctx.stickers.screening(FAMILY, settings)] == ["family", "global"]
    with pytest.raises(AgentError, match="正式会话"):
        ctx.stickers.screening(FORMAL, settings)
    assert _candidate_description(lab).splitlines() == ["用法：想半天还是卡住了", "画面：一台过热的电脑"]


def _pair_sim_wechat(ctx):
    for ch in ctx.config.current.channels.channels:
        if ch.id == "sim_wechat":
            ch.paired_with = "sim_wechat_owner"
        elif ch.id == "sim_wechat_owner":
            ch.paired_with = "sim_wechat"


@pytest.mark.parametrize("place_id,other_id", [("wxid_fixture_peer", "wxid_yyy"), ("123@chatroom", "456@chatroom")])
def test_wechat_scopes_align_only_for_same_place(place_id, other_id):
    assistant, owner = f"wechat:{place_id}", f"wechat_owner:{place_id}"
    pairs = {"wechat": "wechat_owner", "wechat_owner": "wechat"}
    settings = StickerSettings(circles={"specific": [owner]})
    assert "specific" in place_scopes(assistant, settings, pairs=pairs)
    for actual, configured in ((assistant, owner), (owner, assistant)):
        sticker = saved("private", ["global", configured])
        assert allowed(sticker, {actual}, settings, pairs=pairs)
        assert allowed(sticker, place_scopes(actual, settings, pairs=pairs), settings, pairs=pairs)
        assert not allowed(sticker, place_scopes(f"wechat:{other_id}", settings, pairs=pairs), settings, pairs=pairs)
        assert not allowed(sticker, place_scopes(f"qq:{place_id}", settings, pairs=pairs), settings, pairs=pairs)


def test_qq_scopes_align_with_paired_with():
    pairs = {"qq": "qq_owner", "qq_owner": "qq"}
    settings = StickerSettings(circles={"lab": ["qq_owner:100001001"]})
    assert "lab" in place_scopes("qq:100001001", settings, pairs=pairs)
    sticker = saved("qq-only", ["qq_owner:100001001"])
    assert allowed(sticker, place_scopes("qq:100001001", settings, pairs=pairs), settings, pairs=pairs)
    assert not allowed(sticker, place_scopes("wechat:100001001", settings, pairs=pairs), settings, pairs=pairs)


async def test_direct_peer_inherits_non_family_circles_through_inbox_and_outbox(ctx, adapter_mock):
    _pair_sim_wechat(ctx)
    ctx.config.current.gate.enforce_label_levels = False
    peer = "sim_wechat:wxid_friend"
    stranger = "sim_wechat:wxid_stranger"
    owner_lab = "sim_wechat_owner:lab@chatroom"
    set_settings(ctx, circles={"demo_lab": [LAB], "family": ["family@chatroom"],
                                "partner": [LAB], "qq": ["sim_qq:other-group"]},
                 peer_circle_inherit_exclude=["family", "partner"])
    add_stickers(ctx, saved("lab-circle", ["demo_lab"]), saved("family-circle", ["family"]),
                 saved("lab-room-only", [owner_lab]), saved("qq-circle", ["qq"]), saved("partner", ["partner"]))
    for route in (peer, stranger):
        ctx.store.places.put(PlaceCard(place_key=route, title=route, kind="direct"))

    for group in (owner_lab, "sim_wechat_owner:family@chatroom", "sim_qq:other-group"):
        channel, group_id = group.split(":")
        await ctx.inbox.accept(channel, [RawEvent(dedup_key=group, occurred_at=ctx.now(),
            seen_from="assistant" if channel == "sim_qq" else "owner", from_self=False,
            place={"id": group_id, "kind": "group", "title": group_id},
            sender={"account": "wxid_friend", "display_name": "同学"},
            content=[{"type": "text", "text": "来打个招呼"}])])

    settings = ctx.stickers.settings()
    assert [item.id for item in ctx.stickers.screening(peer, settings)] == ["lab-circle"]
    assert ctx.stickers.screening(stranger, settings) == []
    result = await send(ctx, delivery_in(ctx, peer), "circle", {"type": "sticker", "sticker_id": "lab-circle"})
    assert result["status"] == "sent"
    body, _ = next(iter(adapter_mock.sent.values()))
    assert body.content[0].source.stickerId == "lab-circle"
    with pytest.raises(AgentError, match="使用范围"):
        ctx.stickers.resolve(SendContent(type="sticker", sticker_id="family-circle"), peer)


async def test_list_respects_current_place_circles_and_scope_filter(ctx):
    add_places(ctx)
    set_settings(ctx, circles={"family": [FAMILY]})
    add_stickers(ctx, saved("family", ["global", "family"]), saved("local", [LAB]), saved("global", ["global"]))
    delivery = delivery_in(ctx, LAB)

    async def list_stickers(call_id, **args):
        result = await tool(ctx, delivery, "capability.call", call_id,
                            {"capability_id": "stickers.list", "args": args})
        return [item["id"] for item in result["data"]["stickers"]]

    assert await list_stickers("visible") == ["local", "global"]
    assert await list_stickers("global", scope="global", query="电脑", kind="saved") == ["global"]
    assert await list_stickers("other", scope="family") == []


@pytest.mark.parametrize("probability", [.1, .3, .49])
def test_sticker_thresholds_accept_low_configured_values(probability):
    settings = StickerSettings(send_threshold=probability, expressive_threshold=probability)
    assert settings.send_threshold == probability


async def test_file_send_triggers_sticker_after_delivery_without_sharing_filename(ctx, tmp_path, adapter_mock, monkeypatch):
    add_places(ctx)
    ctx.config.current.gate.enforce_label_levels = False
    ctx.config.current.judges.implementation = "decisions"
    add_stickers(ctx, saved("local", [LAB]))
    path = tmp_path / "internal-filename.gif"
    path.write_bytes(GIF)
    drafts = []

    async def choose(candidates, draft, recent, settings, *, threshold, trace_id, cadence):
        drafts.append(draft)
        assert [part.type for body, _ in adapter_mock.sent.values() for part in body.content] == ["file"]
        return candidates[0].id

    monkeypatch.setattr(ctx.stickers, "choose", choose)
    result = await send(ctx, delivery_in(ctx, LAB), "file", {"type": "file", "local_path": str(path)})
    assert result["status"] == "sent"
    await asyncio.gather(*ctx.stickers.auto_tasks.values())
    assert drafts == ["[发送了 1 个附件]"]
    assert [part.type for body, _ in adapter_mock.sent.values() for part in body.content] == ["file", "sticker"]


@pytest.mark.parametrize("source", ["file", "saved", "pack", "catalog"])
async def test_outbox_resolves_sticker_to_adapter_payload(ctx, tmp_path, adapter_mock, source):
    add_places(ctx)
    ctx.config.current.gate.enforce_label_levels = False
    if source == "file":
        path = tmp_path / "thinking.gif"
        path.write_bytes(GIF)
        part = {"local_path": str(path)}
    elif source == "catalog":
        add_stickers(ctx, saved("registered", [LAB]))
        part = {"sticker_id": "registered"}
    else:
        value = {"kind": source, "stickerId": "native"}
        if source == "pack":
            value["packId"] = "pack-1"
        part = {"source": value}
    delivery = delivery_in(ctx, LAB)
    result = await send(ctx, delivery, "single", {"type": "sticker", **part})
    assert result["status"] == "sent"
    body, _ = next(iter(adapter_mock.sent.values()))
    sticker, = body.content
    assert sticker.type == "sticker" and sticker.sticker_id is None
    if source == "file":
        assert sticker.name == path.name and sticker.mime == "image/gif"
        assert not Path(sticker.path).is_absolute()
        assert (ctx.store.path / "files" / sticker.path).read_bytes() == GIF
    else:
        assert sticker.source.model_dump() == (
            {"kind": "saved", "stickerId": "registered"} if source == "catalog" else value)


async def test_outbox_blocks_catalog_stickers_from_other_scopes_and_formal_routes(ctx, adapter_mock):
    add_places(ctx)
    ctx.config.current.gate.enforce_label_levels = False
    add_stickers(ctx, saved("lab", [LAB]))
    for route, part in [(FAMILY, {"sticker_id": "lab"}),
                        (FAMILY, {"source": {"kind": "saved", "stickerId": "lab"}}),
                        (FORMAL, {"source": {"kind": "saved", "stickerId": "unknown"}})]:
        result = await send(ctx, delivery_in(ctx, route), "scope", {"type": "sticker", **part})
        assert result["status"] == "failed"
        assert ctx.store.sends.require(result["snd_id"]).last_error.code == "forbidden"
    assert all(all(part.type != "sticker" for part in body.content) for body, _ in adapter_mock.sent.values())


async def test_outbox_does_not_resubmit_same_explicit_sticker_with_edited_text(ctx):
    add_places(ctx)
    ctx.config.current.gate.enforce_label_levels = False
    delivery = delivery_in(ctx, LAB)
    sticker = {"type": "sticker", "source": {"kind": "saved", "stickerId": "same"}}
    assert (await send(ctx, delivery, "first", {"type": "text", "text": "原句"}, sticker))["status"] == "sent"
    with pytest.raises(AgentError, match="相同表情"):
        await send(ctx, delivery, "second", {"type": "text", "text": "改了正文"}, sticker)


async def test_decisions_native_batch_respects_cooldown_and_threshold(ctx, adapter_mock, monkeypatch):
    add_places(ctx)
    ctx.config.current.gate.enforce_label_levels = False
    ctx.config.current.judges.implementation = "decisions"
    ctx.config.current.judges.model = "gemini-decision-1"
    set_settings(ctx, decisions_endpoint="https://decisions.test/v1beta/decisions",
                 decisions_key_env="STICKER_TEST_KEY")
    monkeypatch.setenv("STICKER_TEST_KEY", "fixture")
    add_stickers(ctx, saved("family-private", [FAMILY], usage_note="家庭专有梗"),
                 saved("lab", [LAB]))
    requests = []
    probability = .71

    def handle(request):
        if request.url.host != "decisions.test":
            return adapter_mock.handle(request)
        assert request.headers["x-goog-api-key"] == "fixture"
        wire = json.loads(request.content)
        requests.append(wire)
        return httpx.Response(200, json={"answers": {
            "should_send_sticker": {"type": "noul", "noul": probability},
        }})

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    for number in range(4):
        answer = await send(ctx, delivery_in(ctx, LAB), str(number),
                            {"type": "text", "text": f"这个梗让我想了半天 {number}"})
        assert answer["status"] == "sent"
        await asyncio.gather(*ctx.stickers.auto_tasks.values())
    assert len(requests) == 1
    assert requests[0]["model"] == "models/gemini-decision-1"
    assert requests[0]["questions"]["should_send_sticker"]["type"] == "noul"
    assert set(requests[0]["questions"]) == {"should_send_sticker"}
    assert json.loads(requests[0]["input"])["candidates"][0].startswith("用法：")
    assert "家庭专有梗" not in json.dumps(requests[0], ensure_ascii=False)
    assert [[part.type for part in body.content] for body, _ in adapter_mock.sent.values()] == [
        ["text"], ["sticker"], ["text"], ["text"], ["text"],
    ]
    set_settings(ctx, decisions_endpoint="https://decisions.test/v1beta/decisions",
                 decisions_key_env="STICKER_TEST_KEY", send_threshold=.42, cooldown_s=0, messages_per_sticker=1)
    probability = .41
    declined = delivery_in(ctx, LAB)
    await send(ctx, declined, "below-threshold", {"type": "text", "text": "纯文字就够"})
    await asyncio.gather(*ctx.stickers.auto_tasks.values())
    probability = .45
    accepted = delivery_in(ctx, LAB)
    await send(ctx, accepted, "follows-threshold", {"type": "text", "text": "显存真冒烟了"})
    await asyncio.gather(*ctx.stickers.auto_tasks.values())
    assert len(requests) == 3
    assert [part.type for body, _ in list(adapter_mock.sent.values())[-3:] for part in body.content] == [
        "text", "text", "sticker",
    ]
    for delivery, expected in ((declined, ("below_threshold", .41)), (accepted, ("selected", .45))):
        detail, = [entry.detail for entry in ctx.store.journal.list(trace_id=delivery.trace_id, module="E4")
                   if entry.detail.get("hook") == "sticker_hook"]
        assert (detail["reason"], detail["should_send_p"]) == expected


async def test_decisions_limits_candidates_to_255(ctx, monkeypatch):
    ctx.config.current.judges.implementation = "decisions"
    candidates = [saved(f"candidate-{index}", [LAB]) for index in range(1500)]
    candidates[-1].tags = ["晚安"]
    add_places(ctx)
    add_stickers(ctx, *candidates)
    settings = StickerSettings(decisions_key_env="TEST_NO_KEY")
    screened = ctx.stickers.screening(LAB, settings)
    assert len(screened) == 1500 and settings.recall_top_k == 20
    recalled = await ctx.stickers.embeddings.recall(screened, ctx.stickers.catalog(), LAB, "晚安", [], settings)
    assert len(recalled) == 255 and recalled[0].id == "candidate-1499"

    async def judge_many(ids, inputs, cfg, *, route, gemini):
        _, raw = build_request(ids, inputs, cfg, model=route.model, gemini=gemini)
        criteria = json.loads(raw)["questions"]["pick_sticker"]["criteria"]
        assert len(criteria) == 255 and "sticker_255" not in criteria
        return {
            ids[0]: JudgeResult(choice="yes", confidence=.95, model=route.model, scores=[
                {"option": "yes", "p": .95}, {"option": "no", "p": .05},
            ]),
            ids[1]: JudgeResult(choice="sticker_254", confidence=.95, model=route.model, scores=[
                {"option": option, "p": .95 if option == "sticker_254" else .05 / 254}
                for option in criteria
            ]),
        }

    monkeypatch.setattr(ctx.judge.decisions, "judge_many", judge_many)
    assert await ctx.stickers.choose(recalled, "回句话", [], settings, threshold=.8) == "candidate-253"


def incoming(ctx, room, ident, *, media=GIF, place_kind="group", sticker=True, from_self=False,
             seen_from="assistant"):
    channel, place = room.split(":", 1)
    directory = ctx.store.path / "files" / channel
    directory.mkdir(exist_ok=True)
    file = directory / f"{ident}.gif"
    file.write_bytes(media)
    return RawEvent(dedup_key=f"{channel}:{ident}", occurred_at=ctx.now(), seen_from=seen_from,
        from_self=from_self, place={"id": place, "kind": place_kind, "title": room},
        sender={"account": "friend", "display_name": "群友"}, content=[
            {"type": "text", "text": "[表情]" if sticker else "[图片]"},
            {"type": "image", "text": STICKER_ATTACHMENT if sticker else file.name,
             "path": f"{channel}/{file.name}", "mime": "image/gif", "name": file.name},
        ])


async def test_inbox_collects_once_by_content_and_owner_can_confirm_scope(ctx):
    add_places(ctx)
    first = incoming(ctx, LAB, "sticker-1")
    duplicate = incoming(ctx, FAMILY, "same-content")
    photo = incoming(ctx, LAB, "photo", media=GIF + b"photo", sticker=False)
    private = incoming(ctx, "sim_wechat:friend", "private", media=sample_gif("blue"), place_kind="direct")
    outgoing = incoming(ctx, LAB, "own", media=GIF + b"own", from_self=True)
    await ctx.inbox.accept("sim_wechat", [first, duplicate, photo, private, outgoing])
    await ctx.inbox.accept("sim_wechat", [first])
    await asyncio.gather(*ctx.stickers.capture_tasks)
    captured_items = ctx.stickers.catalog().read().stickers
    assert len(captured_items) == 2
    captured = next(item for item in captured_items if item.origin_place == LAB)
    captured_dm = next(item for item in captured_items if item.origin_place == "sim_wechat:friend")
    assert captured.creator == "stolen" and captured.origin_place == LAB
    assert captured.scopes == [LAB] and not captured.needs_owner_note
    assert captured_dm.creator == "stolen" and captured_dm.scopes == ["sim_wechat:friend"] and not captured_dm.needs_owner_note
    assert ctx.stickers.catalog().file_path(captured.source).read_bytes() == GIF
    assert [item.id for item in ctx.stickers.screening(LAB, StickerSettings())] == [captured.id]
    with pytest.raises(AgentError, match="使用范围"):
        ctx.stickers.resolve(SendContent(type="sticker", sticker_id=captured.id), FAMILY)

    owner = delivery_in(ctx, "console:owner", owner=True)
    arguments = {"capability_id": "stickers.update",
                 "args": {"sticker_id": captured.id, "usage_note": "遇到显存不足时", "scopes": [LAB]}}
    with pytest.raises(AgentError, match="仅按本人指示"):
        await tool(ctx, delivery_in(ctx, LAB), "capability.call", "denied", arguments)
    updated = await tool(ctx, owner, "capability.call", "approved", arguments)
    assert updated["data"]["needs_owner_note"] is False
    assert [item.id for item in ctx.stickers.screening(LAB, StickerSettings())] == [captured.id]
    assert ctx.stickers.screening(FAMILY, StickerSettings()) == []


@pytest.mark.parametrize("blocked", ["family@chatroom", FAMILY, "sim_wechat_owner:family@chatroom"])
async def test_inbox_does_not_collect_others_stickers_in_excluded_family_group(ctx, blocked):
    _pair_sim_wechat(ctx)
    add_places(ctx)
    set_settings(ctx, no_collect_others_places=[blocked])
    await ctx.inbox.accept("sim_wechat", [incoming(ctx, FAMILY, "family-sticker"),
                           incoming(ctx, LAB, "lab-sticker", media=sample_gif("blue"))])
    await asyncio.gather(*ctx.stickers.capture_tasks)
    captured, = ctx.stickers.catalog().read().stickers
    assert captured.origin_place == LAB


async def test_capture_from_owner_channel_can_be_used_in_same_wechat_group(ctx):
    _pair_sim_wechat(ctx)
    add_places(ctx)
    place = "sim_wechat_owner:lab@chatroom"
    await ctx.inbox.accept("sim_wechat_owner", [incoming(ctx, place, "owner-view", seen_from="owner")])
    await asyncio.gather(*ctx.stickers.capture_tasks)
    captured, = ctx.stickers.catalog().read().stickers
    assert captured.scopes == [place]
    part = SendContent(type="sticker", sticker_id=captured.id)
    assert Path(ctx.stickers.resolve(part, LAB).local_path).read_bytes() == GIF
    with pytest.raises(AgentError, match="使用范围"):
        ctx.stickers.resolve(part, FAMILY)


async def test_custom_registration_enforces_size_and_freezes_retry_payload(ctx):
    add_places(ctx)
    catalog = ctx.stickers.catalog()
    directory = catalog.root / "custom"
    directory.mkdir(parents=True)
    file = directory / "thinking.gif"
    file.write_bytes(b"GIF89a\xf1\x00" + GIF[8:])
    delivery = delivery_in(ctx, LAB)
    data = {"capability_id": "stickers.register", "args": {
        "sticker_id": "thinking", "path": "custom/thinking.gif",
        "literal": "芯片冒烟", "usage_note": "调试卡住时", "scopes": [LAB],
        "tags": ["疑惑"], "pack_title": "芯片日常",
    }}
    with pytest.raises(AgentError, match="240"):
        await tool(ctx, delivery, "capability.call", "too-big", data)
    file.write_bytes(GIF)
    result = await tool(ctx, delivery, "capability.call", "valid", data)
    assert result["data"]["id"] == "thinking"
    registered, = catalog.read().stickers
    assert (registered.tags, registered.pack_title) == (["疑惑"], "芯片日常")
    part = SendContent(type="sticker", sticker_id="thinking")
    from hypo_agent.schema import SendRequest
    request = SendRequest(id="snd_frozen", trace_id=delivery.trace_id, dlv_id=delivery.id,
                          from_node=delivery.node_id, kind="say", target={"place": LAB},
                          content=[part], content_hash="fixture")
    body, = ctx.stickers.prepare(request, LAB, AdapterCapabilities(), [part], automatic=False)
    assert body.local_path == str(file)
    file.write_bytes(GIF + b"new")
    with pytest.raises(AgentError, match="表情文件已改变"):
        ctx.stickers.prepare(request, LAB, AdapterCapabilities(), [part], automatic=False)


async def test_sticker_selection_uses_openai_chat_primary(ctx, monkeypatch):
    cfg = ctx.config.current.judges
    cfg.implementation = "openai_chat"
    cfg.model = "fixture-model"
    cfg.endpoint = "https://judge.invalid/chat"
    cfg.api_key_env = "STICKER_CHAT_TEST"
    monkeypatch.setenv("STICKER_CHAT_TEST", "fixture")

    def respond(request):
        assert request.url.host == "judge.invalid"
        data = json.loads(request.content)
        assert data["model"] == "fixture-model"
        body = json.loads(data["messages"][-1]["content"])
        assert {question["name"] for question in body["questions"]} == {"should_send_sticker"}
        reply = json.dumps({"answers": [
            {"name": "should_send_sticker", "choice": "yes", "confidence": .9},
        ]})
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}}]})

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    selected = await ctx.stickers.choose([saved("candidate", [LAB])], "这下终于好了", [],
                                         StickerSettings(), threshold=.8)
    assert selected == "candidate"


async def test_sticker_pick_sends_sender_perspective_with_the_reply_draft(ctx, monkeypatch):
    ctx.config.current.judges.implementation = "decisions"
    draft = "你这回把锅甩得挺快啊"
    history = ["这次翻车跟我没关系"]

    async def judge_many(ids, inputs, cfg, *, route, gemini):
        _, raw = build_request(ids, inputs, cfg, model=route.model, gemini=gemini)
        body = json.loads(raw)
        assert json.loads(body["input"]) == {"text": draft, "history": history}
        pick = body["questions"]["pick_sticker"]
        assert "发送者（小助理自己）这句待发答复（text）" in pick["instructions"]
        assert "分清是在吐槽/批评别人还是自己认错" in pick["instructions"]
        assert "优先考虑该人物对应的贴切表情" in pick["instructions"]
        assert pick["criteria"].keys() == {"sticker_0", "sticker_1"}
        return {
            "should_send_sticker": JudgeResult(choice="yes", confidence=.95, model=route.model,
                scores=[{"option": "yes", "p": .95}, {"option": "no", "p": .05}]),
            "pick_sticker": JudgeResult(choice="sticker_1", confidence=.95, model=route.model,
                scores=[{"option": "sticker_1", "p": .95}, {"option": "sticker_0", "p": .05}]),
        }

    monkeypatch.setattr(ctx.judge.decisions, "judge_many", judge_many)
    candidates = [saved("apology", [LAB], usage_note="我错了哥"), saved("tease", [LAB], usage_note="吐槽别人甩锅")]
    assert await ctx.stickers.choose(candidates, draft, history, StickerSettings(), threshold=.8) == "tease"


@pytest.mark.parametrize("probabilities", [(.45, .35, .15, .05), (.90, .05, .05), (1 / 13,) * 13])
async def test_sticker_pick_uses_highest_score_in_recall_order(ctx, monkeypatch, probabilities):
    ctx.config.current.judges.implementation = "decisions"
    settings = StickerSettings(decisions_endpoint="https://decisions.test/v1beta/decisions",
                               decisions_key_env="STICKER_SAMPLING_TEST_KEY")
    monkeypatch.setenv(settings.decisions_key_env, "fixture")
    candidates = [saved(f"candidate-{index}", [LAB]) for index in range(len(probabilities))]
    options = [f"sticker_{index}" for index in range(len(probabilities))]

    def respond(request):
        assert request.url.host == "decisions.test"
        criteria = json.loads(request.content)["questions"]["pick_sticker"]["criteria"]
        assert list(criteria) == options
        return httpx.Response(200, json={"answers": {
            "should_send_sticker": {"type": "noul", "noul": .95},
            "pick_sticker": {"type": "choice", "choice": options[0], "confidence": probabilities[0],
                "probabilities": dict(reversed(list(zip(options, probabilities, strict=True))))},
        }})

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    assert await ctx.stickers.choose(candidates, "回句话", [], settings, threshold=.8) == candidates[0].id


@pytest.mark.parametrize(("count", "expected"), [(3, [0, 1, 2]), (8, [0, 1, 2, 3, 4, 5, 6, 0])])
async def test_automatic_stickers_skip_recent_selections_per_route(ctx, adapter_mock, monkeypatch, count, expected):
    add_places(ctx)
    ctx.config.current.gate.enforce_label_levels = False
    ctx.config.current.judges.implementation = "decisions"
    set_settings(ctx, decisions_endpoint="https://decisions.test/v1beta/decisions",
                 decisions_key_env="STICKER_RECENT_TEST_KEY", cooldown_s=0, messages_per_sticker=1)
    monkeypatch.setenv("STICKER_RECENT_TEST_KEY", "fixture")
    add_stickers(ctx, *(saved(f"candidate-{index}", [LAB, FAMILY]) for index in range(count)))

    def respond(request):
        if request.url.host != "decisions.test":
            return adapter_mock.handle(request)
        questions = json.loads(request.content)["questions"]
        if "pick_sticker" not in questions:
            return httpx.Response(200, json={"answers": {"should_send_sticker": {"type": "noul", "noul": .95}}})
        criteria = questions["pick_sticker"]["criteria"]
        first = next(iter(criteria))
        return httpx.Response(200, json={"answers": {
            "should_send_sticker": {"type": "noul", "noul": .95},
            "pick_sticker": {"type": "choice", "choice": first, "confidence": 1,
                "probabilities": {option: int(option == first) for option in criteria}},
        }})

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    routes = [LAB, FAMILY, *([LAB] * (len(expected) - 1))]
    for index, route in enumerate(routes):
        result = await send(ctx, delivery_in(ctx, route), str(index), {"type": "text", "text": f"回复 {index}"})
        assert result["status"] == "sent"
        await asyncio.gather(*ctx.stickers.auto_tasks.values())

    stickers = [(body.place_id, part.source.stickerId) for body, _ in adapter_mock.sent.values()
                for part in body.content if part.type == "sticker"]
    assert stickers == [(route.partition(":")[2], f"candidate-{index}")
                        for route, index in zip(routes, [expected[0], 0, *expected[1:]], strict=True)]


async def test_invalid_auto_sticker_settings_record_error_then_send_text(ctx, adapter_mock, caplog):
    add_places(ctx)
    ctx.config.current.judges.implementation = "decisions"
    ctx.config.current.gate.enforce_label_levels = False
    set_settings(ctx, send_threshold=1.5)
    delivery = delivery_in(ctx, LAB)
    answer = await send(ctx, delivery, "invalid-settings", {"type": "text", "text": "请查看进度"})
    assert answer["status"] == "sent"
    await asyncio.gather(*ctx.stickers.auto_tasks.values())
    assert [[part.type for part in body.content] for body, _ in adapter_mock.sent.values()] == [["text"]]
    entry, = ctx.store.journal.list(trace_id=delivery.trace_id, module="behavior", action="error")
    assert entry.outcome == "failed" and entry.detail["reason_code"] == "settings_unavailable"
    assert entry.detail["invocation_id"] in caplog.text


async def test_text_receipt_does_not_wait_for_automatic_sticker(ctx, adapter_mock, monkeypatch):
    add_places(ctx)
    ctx.config.current.gate.enforce_label_levels = False
    ctx.config.current.judges.implementation = "decisions"
    add_stickers(ctx, saved("after-text", [LAB]))
    selecting, allow_selection = asyncio.Event(), asyncio.Event()

    async def choose(*args, **kwargs):
        selecting.set()
        await allow_selection.wait()
        return "after-text"

    monkeypatch.setattr(ctx.stickers, "choose", choose)
    try:
        delivery = delivery_in(ctx, LAB)
        answer = await asyncio.wait_for(send(ctx, delivery, "no-block", {"type": "text", "text": "正文"}), 1)
        assert answer["status"] == "sent"
        await asyncio.wait_for(selecting.wait(), 1)
        assert [[part.type for part in body.content] for body, _ in adapter_mock.sent.values()] == [["text"]]
        allow_selection.set()
        await asyncio.gather(*ctx.stickers.auto_tasks.values())
        assert [[part.type for part in body.content] for body, _ in adapter_mock.sent.values()] == [["text"], ["sticker"]]
        child, = [request for request in ctx.store.sends.list() if request.origin_snd_id == answer["snd_id"]]
        assert child.status == "sent"
    finally:
        await ctx.stickers.stop_auto()


def test_catalog_cache_tracks_atomic_catalog_updates(ctx, monkeypatch):
    from hypo_agent.stickers.catalog import Catalog

    add_places(ctx)
    add_stickers(ctx, saved("initial", [LAB]))
    read = Catalog.read
    versions = []

    def count(catalog):
        versions.append(catalog.path.stat().st_ino)
        return read(catalog)

    monkeypatch.setattr(Catalog, "read", count)
    assert [item.id for item in ctx.stickers.screening(LAB, StickerSettings())] == ["initial"]
    assert [item.id for item in ctx.stickers.screening(LAB, StickerSettings())] == ["initial"]
    assert len(versions) == 1
    add_stickers(ctx, saved("updated", [LAB]))
    assert [item.id for item in ctx.stickers.screening(LAB, StickerSettings())] == ["initial", "updated"]
    assert versions[-1] != versions[0]


async def test_slow_capture_finishes_after_inbound_hook(ctx, monkeypatch):
    import threading
    from hypo_agent.stickers.catalog import Catalog

    entered, release = threading.Event(), threading.Event()
    original = Catalog.capture

    def slow_capture(self, *args, **kwargs):
        entered.set()
        assert release.wait(3)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Catalog, "capture", slow_capture)
    add_places(ctx)
    try:
        await ctx.inbox.accept("sim_wechat", [incoming(ctx, LAB, "slow")])
        assert await asyncio.to_thread(entered.wait, 1)
        assert ctx.stickers.capture_tasks and not ctx.stickers.catalog().read().stickers
        await asyncio.sleep(ctx.behavior.timeout_s * 1.5)
    finally:
        release.set()
        await asyncio.gather(*ctx.stickers.capture_tasks)
    entries = ctx.store.journal.list(module="behavior", limit=None)
    assert any(e.detail.get("reason_code") == "captured" for e in entries)
    assert not any(e.detail.get("reason_code") == "timeout" for e in entries)


async def test_auto_sticker_waits_for_same_turn_and_inflight_media(ctx, adapter_mock, tmp_path, monkeypatch):
    add_places(ctx)
    ctx.config.current.gate.enforce_label_levels = False
    ctx.config.current.judges.implementation = "decisions"
    add_stickers(ctx, saved("after", [LAB]))
    delivery = delivery_in(ctx, LAB)
    drafts = []

    async def choose(candidates, draft, *args, **kwargs):
        drafts.append(draft)
        return "after"

    monkeypatch.setattr(ctx.stickers, "choose", choose)
    worker = asyncio.create_task(asyncio.Event().wait())
    monkeypatch.setitem(ctx.runtime.workers, delivery.node_id, worker)
    try:
        await send(ctx, delivery, "caption", {"type": "text", "text": "说明"})
        await send(ctx, delivery, "extra", {"type": "text", "text": "补充"})
        # 模型在两次调用之间仍在处理同一轮回复。
        await asyncio.sleep(.45)
        assert not drafts
        path = tmp_path / "report.pdf"
        path.write_bytes(b"report")
        await send(ctx, delivery, "pdf", {"type": "file", "local_path": str(path)})
        # 本轮结束时同会话仍有后台发送。其他会话保持忙碌不影响这里。
        async with ctx.outbound.target_locks.setdefault((FAMILY, None), asyncio.Lock()):
            async with ctx.outbound.target_locks.setdefault((LAB, None), asyncio.Lock()):
                delivery.status = "finished"
                ctx.store.deliveries.put(delivery)
                await asyncio.sleep(.45)
                assert [body.content[0].type for body, _ in adapter_mock.sent.values()] == ["text", "text", "file"]
                assert not drafts
            await asyncio.wait_for(asyncio.gather(*ctx.stickers.auto_tasks.values()), 2)
        assert [body.content[0].type for body, _ in adapter_mock.sent.values()] == ["text", "text", "file", "sticker"]
        assert drafts == ["说明\n补充\n[发送了 1 个附件]"]
        assert ctx.stickers.cadence(LAB)["reply_seq"] == 1
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await ctx.stickers.stop_auto()


async def test_auto_sticker_expires_while_route_busy(ctx, adapter_mock, monkeypatch):
    from unittest.mock import AsyncMock

    add_places(ctx)
    ctx.config.current.gate.enforce_label_levels = False
    ctx.config.current.judges.implementation = "decisions"
    add_stickers(ctx, saved("late", [LAB]))
    delivery = delivery_in(ctx, LAB)
    monkeypatch.setattr(ctx.stickers, "choose", AsyncMock(return_value="late"))
    monkeypatch.setattr("hypo_agent.stickers.AUTO_WAIT_LIMIT_S", .03)
    monkeypatch.setattr("hypo_agent.stickers.AUTO_SETTLE_S", .005)
    monkeypatch.setattr(ctx.outbound, "route_busy", lambda route: True)
    await send(ctx, delivery, "caption", {"type": "text", "text": "说明"})
    await asyncio.wait_for(asyncio.gather(*ctx.stickers.auto_tasks.values()), 1)
    assert not ctx.stickers.has_pending_auto(delivery.trace_id)
    assert [body.content[0].type for body, _ in adapter_mock.sent.values()] == ["text"]
    assert any(entry.detail.get("reason") == "reply_wait_timeout" and entry.outcome == "skipped"
               for entry in ctx.store.journal.list(trace_id=delivery.trace_id, module="E4"))


@pytest.mark.parametrize("probability", [.52, .95])
async def test_highest_score_wins_even_for_large_file(ctx, monkeypatch, probability):
    size = 262145
    ctx.config.current.judges.implementation = "decisions"
    catalog = ctx.stickers.catalog()
    catalog.root.mkdir(parents=True, exist_ok=True)
    (catalog.root / "local.gif").write_bytes(GIF.ljust(size, b"\0"))
    local = Sticker(id="local", creator="saved", source={"kind": "file", "path": "local.gif"},
                    scopes=[LAB], literal="本机表情")

    async def judge(*args, **kwargs):
        return {
            "should_send_sticker": JudgeResult(choice="yes", confidence=.95, model="test"),
            "pick_sticker": JudgeResult(choice="sticker_0", confidence=probability, model="test",
                scores=[{"option": "sticker_0", "p": probability}, {"option": "sticker_1", "p": 1 - probability}]),
        }

    monkeypatch.setattr(ctx.judge, "judge_auxiliary", judge)
    candidates = [local, saved("native", [LAB])]
    result = await ctx.stickers.choose(candidates, "回复", [], StickerSettings(), threshold=.8)
    assert result == "local"


async def test_explicit_large_local_sticker_ignores_auto_size_preference(ctx, adapter_mock):
    add_places(ctx)
    ctx.config.current.gate.enforce_label_levels = False
    set_settings(ctx, auto_max_local_bytes=1)
    add_stickers(ctx, Sticker(id="local", creator="saved", source={"kind": "file", "path": "local.gif"},
                             scopes=[LAB], literal="本机表情"))
    path = ctx.stickers.catalog().root / "local.gif"
    path.write_bytes(GIF)
    result = await send(ctx, delivery_in(ctx, LAB), "manual", {"type": "sticker", "sticker_id": "local"})
    assert result["status"] == "sent"
    body, _ = next(iter(adapter_mock.sent.values()))
    assert body.content[0].local_path == str(path)


async def test_exclusive_places_share_visibility_and_rank_terms(ctx):
    add_places(ctx)
    set_settings(ctx, circles={"lab": [LAB]}, peer_circle_inherit_exclude=["partner"])
    pack = Sticker(id="best", creator="pack", source={"kind": "pack", "packId": "funny", "stickerId": "one"},
                   literal="猫", tags=["晚安"], pack_title="Sleep Club", scopes=["lab", "partner"])
    add_stickers(ctx, saved("generic", ["global"]), saved("mixed", ["global", "family"]),
                 saved("local", [LAB], literal="晚安"), pack)
    delivery = delivery_in(ctx, LAB)

    async def listing(key, **args):
        result = await tool(ctx, delivery, "capability.call", key,
                            {"capability_id": "stickers.list", "args": {"scope": LAB, **args}})
        return result["data"]

    assert [s["id"] for s in (await listing("all"))["stickers"]] == ["generic", "local", "best"]
    _pair_sim_wechat(ctx)
    set_settings(ctx, circles={"lab": [LAB]}, exclusive_places=["sim_wechat_owner:lab@chatroom"])
    assert [s["id"] for s in (await listing("exclusive"))["stickers"]] == ["local", "best"]
    with pytest.raises(AgentError, match="使用范围"):
        ctx.stickers.resolve(SendContent(type="sticker", sticker_id="generic"), LAB)
    with pytest.raises(AgentError, match="使用范围"):
        ctx.stickers.resolve(SendContent(type="sticker", source={"kind": "saved", "stickerId": "unknown"}), LAB)
    data = await listing("rank", query="sleep 晚安", limit=1)
    assert data["total"] == 2 and data["returned"] == 1
    item, = data["stickers"]
    assert item["id"] == "best" and not {"packId", "stickerId", "scopes"}.intersection(item)
    assert (await listing("pack", query="funny"))["stickers"] == [item]


@pytest.mark.parametrize("claim", ["list", "manual"])
async def test_only_manual_send_claims_turn(ctx, adapter_mock, monkeypatch, claim):
    from unittest.mock import AsyncMock

    add_places(ctx)
    ctx.config.current.judges.implementation = "decisions"
    ctx.config.current.gate.enforce_label_levels = False
    add_stickers(ctx, saved("ours", [LAB]))
    choose = AsyncMock(return_value="ours")
    monkeypatch.setattr(ctx.stickers, "choose", choose)
    delivery = delivery_in(ctx, LAB)
    await send(ctx, delivery, "first", {"type": "text", "text": "先说一句"})
    if claim == "list":
        await tool(ctx, delivery, "capability.call", "list", {"capability_id": "stickers.list", "args": {}})
    else:
        await send(ctx, delivery, "manual", {"type": "sticker", "sticker_id": "ours"})
    await asyncio.gather(*ctx.stickers.auto_tasks.values())
    assert ctx.stickers.cadence(LAB)["recent_ids"] == ["ours"]
    if claim == "list":
        choose.assert_awaited_once()
        return
    choose.assert_not_awaited()
    assert any(entry.detail.get("reason") == "main_claimed"
               for entry in ctx.store.journal.list(trace_id=delivery.trace_id, module="E4"))


async def test_turn_transcript_guide_threshold_and_confirmed_cadence(ctx, adapter_mock, monkeypatch):
    from hypo_agent.schema import Event, Guide

    add_places(ctx)
    ctx.config.current.judges.implementation = "decisions"
    ctx.config.current.gate.enforce_label_levels = False
    monkeypatch.setattr("hypo_agent.stickers.AUTO_SETTLE_S", .01)
    sticker = saved("ours", [LAB])
    sticker.tags = ["玩笑"]
    add_stickers(ctx, sticker)
    set_settings(ctx, expressive_tags=["玩笑"], messages_per_sticker=2, cooldown_s=120)
    ctx.store.guides.put(Guide(id="lab", scopes=[f"place:{LAB}"], summary="仅限熟人梗",
                               body="整篇内容", confirmed_at=ctx.now(), version=1))
    probability = .79
    seen = []

    async def judge(questions, inputs, **kwargs):
        seen.append(inputs["history"])
        return {"should_send_sticker": JudgeResult(choice="yes", confidence=probability, model="test")}

    monkeypatch.setattr(ctx.judge, "judge_auxiliary", judge)

    async def reply():
        delivery = delivery_in(ctx, LAB)
        delivery.events = [Event(id=new_id("evt"), kind="message", dedup_key=delivery.id, channel_id="sim_wechat",
            place={"id": "lab@chatroom", "kind": "group", "title": "实验室"}, bat_id=delivery.trace_id,
            occurred_at=ctx.now(), received_at=ctx.now(), enrich={"transcript": {"status": "ok", "text": "太好笑了"}})]
        ctx.store.deliveries.put(delivery)
        await send(ctx, delivery, "reply", {"type": "text", "text": "哈哈哈"})
        await asyncio.gather(*ctx.stickers.auto_tasks.values())
        detail, = [entry.detail for entry in ctx.store.journal.list(trace_id=delivery.trace_id, module="E4")
                   if entry.detail.get("hook") == "sticker_hook"]
        assert detail["cadence"]["reply_seq"] > 0
        return detail["reason"]

    assert await reply() == "expressive_below_threshold"
    assert seen == [["太好笑了", "会话指南：仅限熟人梗"]]
    assert ctx.stickers.cadence(LAB)["last_sticker_at"] is None
    probability = .80
    assert await reply() == "selected"
    assert ctx.stickers.cadence(LAB)["last_sticker_seq"] == 2
    assert await reply() == "cooldown"
    set_settings(ctx, expressive_tags=["玩笑"], messages_per_sticker=3, cooldown_s=0)
    assert await reply() == "cadence"
    assert await reply() == "selected"
    assert ctx.stickers.cadence(LAB)["recent_ids"] == ["ours", "ours"]


async def test_failed_auto_send_does_not_change_sticker_history(ctx, adapter_mock, monkeypatch):
    from unittest.mock import AsyncMock

    add_places(ctx)
    ctx.config.current.judges.implementation = "decisions"
    ctx.config.current.gate.enforce_label_levels = False
    add_stickers(ctx, saved("ours", [LAB]))
    monkeypatch.setattr(ctx.stickers, "choose", AsyncMock(return_value="ours"))

    def respond(request):
        if request.method == "POST" and json.loads(request.content)["content"][0]["type"] == "sticker":
            return adapter_mock.error(400, "invalid_request", "表情不可用")
        return adapter_mock.handle(request)

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    await send(ctx, delivery_in(ctx, LAB), "reply", {"type": "text", "text": "哈哈哈"})
    await asyncio.gather(*ctx.stickers.auto_tasks.values())
    child, = [request for request in ctx.store.sends.list() if ctx.stickers.is_auto(request)]
    assert child.status == "failed"
    assert ctx.stickers.cadence(LAB) == {
        "reply_seq": 1, "last_sticker_seq": 0, "last_sticker_at": None, "recent_ids": []}


@pytest.mark.parametrize("cancelled", [True, False])
async def test_auto_resume_counts_receipts_once(ctx, adapter_mock, monkeypatch, cancelled):
    from unittest.mock import AsyncMock

    add_places(ctx)
    ctx.config.current.judges.implementation = "decisions"
    ctx.config.current.gate.enforce_label_levels = False
    add_stickers(ctx, saved("ours", [LAB]))
    choose = AsyncMock(return_value="ours")
    monkeypatch.setattr(ctx.stickers, "choose", choose)
    delivery = delivery_in(ctx, LAB)
    await send(ctx, delivery, "first", {"type": "text", "text": "先说一句"})
    await send(ctx, delivery, "second", {"type": "text", "text": "再补一句"})
    await ctx.stickers.stop_auto()
    assert ctx.stickers.has_pending_auto(delivery.trace_id)
    delivery.status = "cancelled" if cancelled else "finished"
    ctx.store.deliveries.put(delivery)
    ctx.stickers.resume_auto()
    await asyncio.gather(*ctx.stickers.auto_tasks.values())
    assert not ctx.stickers.has_pending_auto(delivery.trace_id)
    for request in ctx.store.sends.list(trace_id=delivery.trace_id, status="sent"):
        ctx.behavior.queue_sent(request, LAB, "query_result")
    await ctx.behavior.drain_sent()
    state = ctx.stickers.cadence(LAB)
    assert state["reply_seq"] == 1
    assert state["recent_ids"] == ([] if cancelled else ["ours"])
    assert choose.await_count == int(not cancelled)
    assert not ctx.stickers.auto_tasks


async def test_update_search_metadata_independently_and_preserve_legacy_fields(ctx):
    add_stickers(ctx, saved("cat", [LAB]))
    owner = delivery_in(ctx, "console:owner", owner=True)
    catalog = ctx.stickers.catalog()

    async def edit(key, **fields):
        result = await tool(ctx, owner, "capability.call", key,
                            {"capability_id": "stickers.update", "args": {"sticker_id": "cat", **fields}})
        return result["data"]

    assert (await edit("tags", tags=["晚安"]))["tags"] == ["晚安"]
    assert (await edit("title", pack_title="困猫"))["pack_title"] == "困猫"
    item, = catalog.read().stickers
    assert (item.tags, item.pack_title, item.scopes) == (["晚安"], "困猫", [LAB])
    catalog.update("cat", "睡觉前", [FAMILY])
    item, = catalog.read().stickers
    assert (item.tags, item.pack_title, item.scopes) == (["晚安"], "困猫", [FAMILY])
    assert (await edit("clear", tags=[]))["tags"] == []


async def test_judge_only_receives_last_six_valid_inbound_events(ctx, monkeypatch):
    from unittest.mock import AsyncMock
    from hypo_agent.schema import Event, Guide

    ctx.store.guides.put(Guide(id="lab", scopes=[f"place:{LAB}"], body="指南", confirmed_at=ctx.now(), version=1))

    def message(text=None, place="lab@chatroom", **fields):
        return Event(id=new_id("evt"), kind="message", dedup_key=new_id("evt"), channel_id="sim_wechat",
                     place={"id": place, "kind": "group", "title": "群"}, bat_id="bat_history",
                     occurred_at=ctx.now(), received_at=ctx.now(),
                     content=[{"type": "text", "text": text}] if text else [], **fields)

    events = [message(str(index)) for index in range(8)]
    events.extend([message("其他群", place="other@chatroom"), message("自己的消息", from_self=True),
                   message(enrich={"transcript": {"status": "ok", "text": "语音"}}),
                   message("  "), message(enrich={"transcript": {"status": "failed"}})])
    choose = AsyncMock(return_value=None)
    monkeypatch.setattr(ctx.stickers, "choose", choose)
    await ctx.stickers._select_for_send(LAB, StickerSettings(), events, "好嘞", [saved("cat", [LAB])],
                                        trace_id="bat_history")
    assert choose.await_args.args[2] == ["3", "4", "5", "6", "7", "语音", "会话指南：指南"]
