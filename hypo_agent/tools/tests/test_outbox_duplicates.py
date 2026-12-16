import asyncio
import json

import httpx
import pytest

from hypo_agent.schema import Account, AgentError, Person, PlaceCard, ToolInvocation
from hypo_agent.tools import Tools
from .test_contact_requests import wechat


TARGET = "sim_wechat:owner-direct"


def text(body):
    return {"type": "text", "text": body}


def local_file(tmp_path, name, data):
    path = tmp_path / name
    path.write_bytes(data)
    return {"type": "file", "local_path": str(path)}


def call(delivery, call_id, *content, target=None):
    return ToolInvocation(dlv_id=delivery.id, tool_call_id=call_id, name="outbox.send",
                          arguments={"target": target or {"place": TARGET}, "content": list(content)})


async def test_unknown_media_send_blocks_edited_and_split_retries(ctx, active_delivery, tmp_path):
    node, delivery = active_delivery
    posted = []
    queries = []
    confirmed = False

    def adapter(req):
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send": True, "can_send_file": True})
        if req.method == "POST":
            posted.append(json.loads(req.content))
            if confirmed:
                return httpx.Response(200, json={"channel_message_id": "corrected"})
            raise httpx.ReadTimeout("本地测试回执超时", request=req)
        queries.append(req.url.path.rsplit("/", 1)[1])
        if confirmed:
            return httpx.Response(200, json={"state": "sent", "channel_message_id": "receipt"})
        return httpx.Response(503, json={"code": "unavailable", "message": "微信发送任务尚无可核实的回执",
                                         "retryable": True})

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(adapter))
    body = ("本次记录包括北楼201室下午三点的现场讨论、已确认的执行顺序、值班同事整理的操作步骤和复核结果。"
            "对应的截图以及演示视频放在附件里，供参加讨论的同事确认。" * 20)[:888]
    edited = body.replace("北楼201室下午三点", "南楼305室下午四点", 1)
    images = [local_file(tmp_path, f"{i}.png", f"image-{i}".encode()) for i in range(2)]
    videos = [local_file(tmp_path, f"{i}.mp4", f"video-{i}".encode()) for i in range(3)]
    original = call(delivery, "original", text(body), *images, *videos)
    result = await ctx.tools.invoke(node.id, original)
    snd_id = result["snd_id"]
    assert result == {"snd_id": snd_id, "status": "unknown",
                      "reason": "已提交给渠道发送，回执待后台核实，严禁重发或拆分重发"}
    assert await Tools(ctx).invoke(node.id, original) == result
    assert await ctx.tools.invoke(node.id, call(delivery, "exact", text(body), *images, *videos)) == result

    original_send = ctx.store.sends.require(snd_id)
    shared_file_id = original_send.content[1].file_id
    prior_file = ctx.store.files.require(shared_file_id)
    alias = prior_file.model_copy(update={"id": "fil_same_path"})
    ctx.store.files.put(alias)
    renamed = local_file(tmp_path, "renamed.png", b"image-0")
    retries = [
        ([text(edited), *images], "相同附件"),
        ([text(edited)], "高度相似的正文"),
        ([{"type": "file", "file_id": shared_file_id}], "相同附件"),
        ([{"type": "file", "file_id": shared_file_id, "as_file": True}], "相同附件"),
        ([{"type": "file", "file_id": alias.id}], "相同附件"),
        ([renamed], "相同附件"),
        ([text(body[:70] + "新的附注")], "高度相似的正文"),
    ]
    for idx, (parts, reason) in enumerate(retries):
        with pytest.raises(AgentError) as rejected:
            await ctx.tools.invoke(node.id, call(delivery, f"retry-{idx}", *parts))
        error = rejected.value.error
        assert error.code == "duplicate" and error.retryable is False
        assert reason in error.message and f"snd_id={snd_id}，状态 unknown" in error.message

    assert len(ctx.store.files.list(limit=None)) == 6  # Five original files and the test's path alias.
    assert len(ctx.store.sends.list(dlv_id=delivery.id, limit=None)) == 1
    assert [item["type"] for item in posted[0]["content"]] == ["text"] + ["file"] * 5
    confirmed = True
    await ctx.outbound.reconcile()
    settled = ctx.store.sends.require(snd_id)
    assert settled.status == "sent" and settled.attempts == 1
    correction = await ctx.tools.invoke(node.id, call(delivery, "edited-after-recovery", text(edited)))
    assert correction["status"] == "sent" and correction["snd_id"] != snd_id
    assert len(posted) == 2 and queries == [snd_id, snd_id]
    assert posted[-1]["content"][0]["text"] == edited


async def test_direct_sent_allows_location_correction_but_blocks_same_content(ctx, active_delivery, tmp_path, adapter_mock):
    node, delivery = active_delivery
    original = "明天下午 3 点在图书馆 2 楼开会，请带上实验记录本和电源线，别迟到。"
    corrected = original.replace("图书馆", "体育馆")
    first = await ctx.tools.invoke(node.id, call(delivery, "original", text(original)))
    second = await ctx.tools.invoke(node.id, call(delivery, "correction", text(corrected)))
    assert first["status"] == second["status"] == "sent" and first["snd_id"] != second["snd_id"]
    assert [send.content[0].text for send, _ in adapter_mock.sent.values()] == [original, corrected]

    assert await ctx.tools.invoke(node.id, call(delivery, "exact", text(original))) == first
    with pytest.raises(AgentError, match="高度相似的正文"):
        await ctx.tools.invoke(node.id, call(delivery, "normalized", text(original.replace(" ", "").rstrip("。") + "！")))

    attachment = local_file(tmp_path, "original.png", b"image")
    assert (await ctx.tools.invoke(node.id, call(delivery, "attachment", attachment)))["status"] == "sent"
    renamed = local_file(tmp_path, "renamed.png", b"image")
    with pytest.raises(AgentError, match="相同附件"):
        await ctx.tools.invoke(node.id, call(delivery, "shared", text("补充一张图"), renamed))
    assert len(adapter_mock.sent) == 3


async def test_distinct_text_image_and_video_followups_send_separately(ctx, active_delivery, tmp_path, adapter_mock):
    node, delivery = active_delivery
    parts = [text("具体安排已确认。"), local_file(tmp_path, "photo.png", b"photo"),
             local_file(tmp_path, "clip.mp4", b"clip"), text("请下午去图书馆领取你的借阅证。")]
    for idx, part in enumerate(parts):
        assert (await ctx.tools.invoke(node.id, call(delivery, str(idx), part)))["status"] == "sent"
    assert [body.content[0].type for body, _ in adapter_mock.sent.values()] == ["text", "file", "file", "text"]


async def test_concurrent_reworded_calls_only_post_once(ctx, active_delivery):
    node, delivery = active_delivery
    entered = asyncio.Event()
    resume = asyncio.Event()
    posts = []

    async def adapter(req):
        if req.method == "GET":
            return httpx.Response(200, json={"can_send": True})
        posts.append(req)
        entered.set()
        await resume.wait()
        return httpx.Response(200, json={"channel_message_id": "receipt"})

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(adapter))
    previous = "请明天下午到会议室领取这次活动的摄影资料以及工作人员的流程安排，记得提前登记。"
    first = asyncio.create_task(ctx.tools.invoke(node.id, call(delivery, "first", text(previous))))
    await asyncio.wait_for(entered.wait(), 2)
    changed = "请 明晚 到会议室领取这次活动的摄影资料，以及工作人员的流程安排，记得提前登记！"
    second = asyncio.create_task(Tools(ctx).invoke(node.id, call(delivery, "second", text(changed))))
    await asyncio.sleep(0)
    resume.set()
    sent, rejected = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), 2)
    assert sent["status"] == "sent" and len(posts) == 1
    assert isinstance(rejected, AgentError) and rejected.error.code == "duplicate"


async def test_canonical_route_rejects_person_and_display_name_repeats(ctx, active_delivery, adapter_mock):
    node, delivery = active_delivery
    person = Person(id="ps_demo", name="蒋烨", accounts=[Account(channel_id="sim_wechat", account="wxid_demo")])
    ctx.store.persons.put(person)
    ctx.config.current.gate.enforce_label_levels = False
    route = "sim_wechat:wxid_demo"
    ctx.store.places.put(PlaceCard(place_key=route, title=person.name, kind="direct", peer_person_id=person.id))
    body = text("下午三点见")
    first = await ctx.tools.invoke(node.id, call(delivery, "route", body, target={"place": route}))
    assert first["status"] == "sent" and ctx.store.get_send_route(first["snd_id"]) == route
    for key, target in (
        ("person", {"person_id": person.id}),
        ("alias", {"place": "sim_wechat:蒋烨"}),
    ):
        with pytest.raises(AgentError) as rejected:
            await ctx.tools.invoke(node.id, call(delivery, key, body, target=target))
        assert rejected.value.error.code == "duplicate"
    assert len(adapter_mock.sent) == 1


async def test_owner_announcements_with_distinct_topics_are_independent(ctx, active_delivery, adapter_mock):
    node, delivery = active_delivery
    route = ctx.config.current.notify.info
    route.channel_id, route.place_id = "sim_tg", "owner-direct"
    route.topics = {"想法记录": "31", "项目进展": "32"}
    def adapter(req):
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"supports_topics": True})
        return adapter_mock.handle(req)

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(adapter))
    body = text("新公告已整理。")
    for topic in route.topics:
        target = {"owner_tier": "info", "topic": topic}
        assert (await ctx.tools.invoke(node.id, call(delivery, topic, body, target=target)))["status"] == "sent"
    assert [wire.topic for wire, _ in adapter_mock.sent.values()] == ["31", "32"]


async def test_confirmed_send_allows_factual_corrections(ctx, active_delivery, adapter_mock):
    node, delivery = active_delivery
    prefix = "请各位按此前定好的流程依次完成签到，并在活动开始之前到达现场等候。"
    posts = ["下午三点、图书馆一楼", "下午五点、实验楼二楼", prefix + "下午三点", prefix + "下午五点"]
    statuses = [(await ctx.tools.invoke(node.id, call(delivery, str(idx), text(body))))["status"]
                for idx, body in enumerate(posts)]
    assert statuses == ["sent", "sent", "sent", "sent"]
    assert len(adapter_mock.sent) == 4


@pytest.mark.parametrize("recover", [False, True])
async def test_uncertain_multipart_matches_exact_short_bubble_but_allows_new_image(ctx, active_delivery, tmp_path,
                                                                                  recover):
    node, delivery = active_delivery
    sent = []
    confirmed = False

    def adapter(req):
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send_file": True})
        if req.method == "GET":
            if confirmed:
                return httpx.Response(200, json={"state": "sent", "channel_message_id": "original"})
            return httpx.Response(503, json={"code": "unavailable", "message": "尚无回执", "retryable": True})
        sent.append(json.loads(req.content)["content"])
        if len(sent) == 1:
            raise httpx.ReadTimeout("测试发送超时", request=req)
        return httpx.Response(200, json={"channel_message_id": "new-image"})

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(adapter))
    original = call(delivery, "original", text("先看这段"), text("现场录像"),
                    local_file(tmp_path, "clip.mp4", b"video"))
    result = await ctx.tools.invoke(node.id, original)
    assert result["status"] == "unknown"
    if recover:
        confirmed = True
        await ctx.outbound.reconcile()
        assert ctx.store.sends.require(result["snd_id"]).status == "sent"
    bubble = call(delivery, "short-bubble", text("现场录像！"))
    if recover:
        assert (await ctx.tools.invoke(node.id, bubble))["status"] == "sent"
    else:
        with pytest.raises(AgentError) as rejected:
            await ctx.tools.invoke(node.id, bubble)
        assert rejected.value.error.code == "duplicate"
    fresh = call(delivery, "new-image", local_file(tmp_path, "fresh.png", b"new image"))
    assert (await ctx.tools.invoke(node.id, fresh))["status"] == "sent"
    expected = [["text", "text", "file"], ["text"], ["file"]] if recover else [["text", "text", "file"], ["file"]]
    assert [[part["type"] for part in body] for body in sent] == expected


@pytest.fixture
def wechat_files(ctx, wechat, monkeypatch):
    from unittest.mock import AsyncMock

    adapter, upstream = wechat
    adapter.bindings["wechat"][0].allow_send_files = True
    ctx.config.current.gate.enforce_label_levels = False
    monkeypatch.setattr(ctx.gate, "notify_owner", AsyncMock())
    target = {"place": "wechat:filehelper"}
    ctx.store.places.put(PlaceCard(place_key=target["place"], title="传输助手", kind="direct"))
    return upstream, target


async def test_partial_image_failure_allows_original_file_and_replacements(ctx, active_delivery, tmp_path, wechat_files):
    node, delivery = active_delivery
    upstream, target = wechat_files
    snd_id = ctx.tools.effect_id(f"{delivery.id}:original", "snd")
    upstream.send_sequences[f"wechat:{snd_id}:file:0"] = ["failed:image_decode_limit"]
    caption = text("请看记录中的图表")
    image = dict(local_file(tmp_path, "report.png", b"original"), image_quality="standard")
    original = call(delivery, "original", caption, image, target=target)
    result = await ctx.tools.invoke(node.id, original)
    assert result["status"] == "failed", result
    assert "第 2 段（图片）确认未发送" in result["reason"] and "image_decode_limit" in result["reason"]
    assert "image_decode_limit" in ctx.gate.notify_owner.await_args.args[1]
    assert await ctx.tools.invoke(node.id, original) == result
    with pytest.raises(AgentError, match="高度相似的正文.*image_decode_limit"):
        await ctx.tools.invoke(node.id, call(delivery, "repeat", caption, target=target))
    retry = delivery.model_copy(update={"id": "dlv_retry"})
    ctx.store.deliveries.put(retry)
    with pytest.raises(AgentError, match="刚才已有另一轮"):
        await ctx.tools.invoke(node.id, call(retry, "repeat", caption, target=target))
    with pytest.raises(AgentError, match="相同附件"):
        await ctx.tools.invoke(node.id, call(delivery, "repeat-image", image, target=target))
    as_file = dict(image, as_file=True)
    with pytest.raises(AgentError):
        await ctx.tools.invoke(node.id, call(delivery, "repeat-caption", caption, as_file, target=target))
    sent = await ctx.tools.invoke(node.id, call(delivery, "as-file", as_file, target=target))
    assert sent["status"] == "sent"
    assert upstream.send_calls[-1]["path"] == upstream.send_calls[1]["path"]
    assert await ctx.tools.invoke(node.id, call(delivery, "replay-file", as_file, target=target)) == sent

    split = local_file(tmp_path, "part.png", b"first half")
    lossless = dict(local_file(tmp_path, "source.png", b"lossless"), as_file=True)
    pdf = local_file(tmp_path, "report.pdf", b"pdf")
    recovery = call(delivery, "recover", split, lossless, pdf, target=target)
    assert (await ctx.tools.invoke(node.id, recovery))["status"] == "sent"
    assert [item["kind"] for item in upstream.send_calls] == ["text", "image", "file", "image", "file", "file"]
    assert upstream.send_calls[1]["imageQuality"] == "standard"
    assert all("imageQuality" not in item for item in upstream.send_calls[2:])


@pytest.mark.parametrize("outcome", ["failed:image_decode_limit", "needs_review"])
async def test_recovery_preserves_accepted_and_uncertain_images(ctx, active_delivery, tmp_path, wechat_files, outcome):
    node, delivery = active_delivery
    upstream, target = wechat_files
    snd_id = ctx.tools.effect_id(f"{delivery.id}:batch", "snd")
    upstream.send_sequences[f"wechat:{snd_id}:file:1"] = [outcome]
    first = local_file(tmp_path, "first.png", b"first")
    second = local_file(tmp_path, "second.png", b"second")
    result = await ctx.tools.invoke(node.id, call(delivery, "batch", text("说明"), first, second, target=target))
    assert result["status"] == "failed"
    with pytest.raises(AgentError, match="相同附件"):
        await ctx.tools.invoke(node.id, call(delivery, "both", dict(first, as_file=True),
                                             dict(second, as_file=True), target=target))
    retry = delivery.model_copy(update={"id": "dlv_recovery"})
    ctx.store.deliveries.put(retry)
    accepted, failed = [{"type": "file", "file_id": part.file_id, "as_file": True}
                        for part in ctx.store.sends.require(snd_id).content if part.type == "file"]
    with pytest.raises(AgentError, match="刚才已有另一轮"):
        await ctx.tools.invoke(node.id, call(retry, "first", accepted, target=target))
    recovery = call(retry, "second", failed, target=target)
    if outcome == "needs_review":
        with pytest.raises(AgentError, match="刚才已有另一轮"):
            await ctx.tools.invoke(node.id, recovery)
        assert len(upstream.send_calls) == 3
    else:
        assert (await ctx.tools.invoke(node.id, recovery))["status"] == "sent"
        assert [item["kind"] for item in upstream.send_calls] == ["text", "image", "image", "file"]


async def test_preflight_failure_allows_same_caption_and_original_file(ctx, active_delivery, tmp_path, wechat_files):
    from PIL import Image

    node, delivery = active_delivery
    upstream, target = wechat_files
    path = tmp_path / "long.png"
    Image.new("1", (100, 32769)).save(path)
    caption = text("这张长图包含全部记录")
    image = {"type": "file", "local_path": str(path)}
    failed = await ctx.tools.invoke(node.id, call(delivery, "oversize", caption, image, target=target))
    assert failed["status"] == "failed" and "100×32769" in failed["reason"] and not upstream.send_calls
    ref = ctx.store.sends.require(failed["snd_id"]).content[1].file_id
    recovery = call(delivery, "lossless", caption, {"type": "file", "file_id": ref, "as_file": True}, target=target)
    assert (await ctx.tools.invoke(node.id, recovery))["status"] == "sent"
    assert [part["kind"] for part in upstream.send_calls] == ["text", "file"]
