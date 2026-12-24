import asyncio
import base64
from datetime import timedelta
from io import BytesIO
import json
from pathlib import Path
from unittest.mock import AsyncMock
import wave

import httpx
from PIL import Image
import pytest

from hypo_agent.config.models import JudgeRouteConfig
from hypo_agent.judge import media
from hypo_agent.judge.decisions import _gemini_rejection, build_request
from hypo_agent.judge.inputs import build_batch_questions, local_time
from hypo_agent import followup
from hypo_agent.schema import Task, FollowUp, AgentError, Label, Place, RawEvent, Sender, new_id
from hypo_agent.switchboard import tagging
from hypo_agent.switchboard.tests.test_cooldown_history import sent


VIDEO = Path(__file__).with_name("fixtures") / "black-frame.mp4"


async def receive(ctx, at, *paths, text=None, owner_direct=False):
    kinds = {"png": "image", "wav": "voice", "silk": "voice", "amr": "voice"}
    raw = RawEvent(dedup_key=f"sim_qq:{new_id('evt')}", occurred_at=at, seen_from="assistant", from_self=False,
        place=Place(id="multimodal", kind="direct" if owner_direct else "group", title="附件测试场所"),
        sender=Sender(account="owner-qq" if owner_direct else "junior-qq", display_name="发言人"),
        # Upstream MIME and storage suffix may be generic. Detection must inspect the file itself.
        content=[{"type": kinds.get(p.suffix[1:], "file"), "path": f"sim_qq/{p.name}",
                  "mime": "application/octet-stream"} for p in paths]
        + ([{"type": "text", "text": text}] if text else []))
    event, = await ctx.inbox.accept("sim_qq", [raw])
    batch = ctx.store.batches.require(event.bat_id)
    if batch.status == "open":
        ctx.switchboard.close(batch, "window")
    return ctx.store.batches.require(batch.id), event


def media_dir(ctx):
    directory = ctx.store.path / "files" / "sim_qq"
    directory.mkdir(exist_ok=True)
    return directory


def picture(path, color="red"):
    Image.new("RGB", (2, 2), color).save(path, format="PNG")
    return path


def wave_file(path):
    with wave.open(str(path), "wb") as audio:
        audio.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        audio.writeframes(b"\x01\x00" * 40)
    return path


def gemini_config(ctx):
    cfg = ctx.config.current
    cfg.judges.implementation = "gemini_decisions"
    cfg.judges.model = "gemini-decision-1"
    cfg.judges.endpoint = "https://gemini.invalid/v1beta/decisions"
    cfg.judges.api_key_env = "TEST_ONLY_GEMINI_DECISIONS"
    cfg.judges.context_fields = []
    return cfg


def gemini_success(data):
    answers = {}
    for name, question in data["questions"].items():
        options = list(question.get("criteria", ("yes", "no")))
        answers[name] = {"type": question["type"], "choice": options[0], "confidence": .9,
            "probabilities": {option: .9 if index == 0 else .1 / (len(options) - 1)
                              for index, option in enumerate(options)}}
    return httpx.Response(200, json={"answers": answers})


@pytest.mark.parametrize("fallback", [False, True])
async def test_registered_attachments_reach_gemini_without_leaking_to_journal(ctx, monkeypatch, fallback):
    cfg = gemini_config(ctx)
    monkeypatch.setenv(cfg.judges.api_key_env, "fixture-only")
    cfg.judges.fallbacks = [JudgeRouteConfig(implementation="openai_chat", api_key_env=cfg.judges.api_key_env,
        model="chat-fixture", endpoint="https://fallback.invalid/v1/chat/completions")]
    directory, now = media_dir(ctx), ctx.now()
    png = picture(directory / "picture.dat")
    pdf = directory / "report.dat"
    Image.new("RGB", (10, 10), "white").save(pdf, format="PDF")
    video = directory / "clip.dat"
    video.write_bytes(VIDEO.read_bytes())
    wav = wave_file(directory / "audio.wav")
    old = picture(directory / "old.png", "green")
    hidden = picture(directory / "hidden.png", "blue")
    await receive(ctx, now - timedelta(minutes=11), old)
    _, private = await receive(ctx, now - timedelta(minutes=2), hidden, text="仅本人可见")
    ref = ctx.store.files.require(private.content[0].file_id)
    ref.labels = [Label(info_class="readonly_private")]
    ctx.store.files.put(ref)
    _, historical = await receive(ctx, now - timedelta(minutes=1), png)
    batch, event = await receive(ctx, now, wav, video, pdf)
    tagging.recognize(ctx, batch, [event])
    context = tagging.read_judge_context(ctx, batch, [event], cfg)
    assert context.history[-1].attachments[0].file_id == historical.content[0].file_id
    assert [att.file_id for att in context.messages[0].attachments] == [part.file_id for part in event.content]
    calls = []

    def handle(request):
        data = json.loads(request.content)
        calls.append((request.url.path, data))
        if request.url.path == "/v1beta/decisions":
            assert request.headers["x-goog-api-key"] == "fixture-only"
            if fallback:
                return httpx.Response(503)
            return gemini_success(data)
        user = json.loads(data["messages"][-1]["content"])
        answers = [{"name": question["name"], "choice": question.get("choices", [{"value": "yes"}])[0]["value"],
                    "confidence": .9} for question in user["questions"]]
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"answers": answers})}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        ctx.judge.decisions.http = ctx.judge.chat_fallback.http = http
        assert await tagging.matter(ctx, batch, [event], cfg)
        # Recovery should reuse the saved answers even if media cannot subsequently be loaded.
        assert await tagging.matter(ctx, batch, [event], cfg)
    assert [path for path, _ in calls] == (["/v1beta/decisions", "/v1/chat/completions"] if fallback else ["/v1beta/decisions"])
    body = calls[0][1]
    assert body["model"] == "models/gemini-decision-1"
    blocks = body["input"]
    assert [block["type"] for block in blocks] == ["text", "text", "image", "text", "audio", "text", "video", "text", "document"]
    assert blocks[1]["text"].startswith("\n[前文 " + local_time(historical.occurred_at, cfg.runtime.timezone))
    assert all(block["text"].startswith("\n[本批 ") for block in blocks[3::2])
    public = json.loads(blocks[0]["text"])
    assert "report.dat" in public["attachments"]
    assert not {"_media", "history"}.intersection(public)
    assert not any(name in blocks[0]["text"] for name in ("old.png", "hidden.png", "仅本人可见"))
    encoded = []
    for block, path, mime in zip(blocks[2::2], (png, wav, video, pdf),
                                ("image/png", "audio/wav", "video/mp4", "application/pdf"), strict=True):
        assert block["mime_type"] == mime
        assert base64.b64decode(block["data"], validate=True) == path.read_bytes()
        encoded.append(block["data"])
    if fallback:
        text = calls[1][1]["messages"][-1]["content"]
        assert json.loads(text)["input"] == public
        assert "_media" not in text and not any(data in text for data in encoded)
    journal, = ctx.store.db.execute("SELECT group_concat(data) FROM journal").fetchone()
    meta, = ctx.store.db.execute("SELECT group_concat(value) FROM meta WHERE key LIKE 'judge:%'").fetchone()
    assert "report.dat" in journal
    assert meta and all(data not in journal and data not in meta for data in encoded)
    assert "_media" not in journal and "_media" not in meta


async def test_owner_voice_reaches_gemini_when_asr_is_unavailable(ctx, monkeypatch):
    cfg = gemini_config(ctx)
    cfg.transcribe.endpoint = None
    monkeypatch.setenv(cfg.judges.api_key_env, "fixture-only")
    ctx.runtime.deliver = AsyncMock()
    ctx.gate.submit = AsyncMock()
    wav = wave_file(media_dir(ctx) / "audio.wav")
    batch, event = await receive(ctx, ctx.now(), wav, owner_direct=True)
    inputs = []

    def handle(request):
        data = json.loads(request.content)
        inputs.append(data["input"])
        return gemini_success(data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        ctx.judge.decisions.http = http
        await ctx.switchboard.process(batch)
        await asyncio.gather(*ctx.switchboard.tasks.values())
    assert ctx.store.events.require(event.id).enrich.transcript.status == "failed"
    [blocks] = inputs
    assert blocks[2]["mime_type"] == "audio/wav" and base64.b64decode(blocks[2]["data"]) == wav.read_bytes()
    assert ctx.store.batches.require(batch.id).status == "routed"
    ctx.runtime.deliver.assert_awaited_once()
    ctx.gate.submit.assert_not_awaited()


@pytest.mark.parametrize("format_name", ["silk", "amr", "mixed", "wav-fallback"])
async def test_untranscribed_owner_voice_gets_repeat_prompt(ctx, format_name, caplog):
    cfg = gemini_config(ctx)
    cfg.transcribe.endpoint = None
    directory = media_dir(ctx)
    if format_name == "wav-fallback":
        cfg.judges.fallbacks = [JudgeRouteConfig(implementation="gemini_decisions", model=cfg.judges.model,
            endpoint=cfg.judges.endpoint, api_key_env=cfg.judges.api_key_env)]
        cfg.judges.implementation = "decisions"
        paths = [wave_file(directory / "supported.wav")]
    else:
        unsupported = directory / ("voice.amr" if format_name == "amr" else "voice.silk")
        unsupported.write_bytes(b"#!AMR\n\x04" if format_name == "amr" else b"\x02#!SILK_V3\x01\x02")
        paths = [wave_file(directory / "supported.wav"), unsupported] if format_name == "mixed" else [unsupported]
    ctx.runtime.deliver = AsyncMock()
    ctx.gate.submit = AsyncMock()
    batch, event = await receive(ctx, ctx.now(), *paths, owner_direct=True)

    def unexpected(request):
        pytest.fail(f"未转写语音不应送给判断器 {request.url.path}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected)) as http:
        ctx.judge.decisions.http = http
        await ctx.switchboard.process(batch)
        await asyncio.gather(*ctx.switchboard.tasks.values())
    assert ctx.store.events.require(event.id).enrich.transcript.status == "failed"
    assert ctx.store.batches.require(batch.id).status == "done"
    ctx.gate.submit.assert_awaited_once()
    assert ctx.gate.submit.call_args.args[0].content[0].text == "这条语音没听清，请再说一遍或打字"
    ctx.runtime.deliver.assert_not_awaited()
    if format_name != "wav-fallback":
        assert "附件格式不受支持或无法识别" in caplog.text


async def test_gemini_retries_media_400_as_text_with_original_timeout(ctx, monkeypatch, caplog):
    cfg = gemini_config(ctx)
    cfg.judges.timeout_s = 12
    monkeypatch.setenv(cfg.judges.api_key_env, "fixture-only")
    png = picture(media_dir(ctx) / "picture.png")
    batch, event = await receive(ctx, ctx.now(), png, text="图片说明")
    tagging.recognize(ctx, batch, [event])
    requests = []

    def handle(request):
        body = json.loads(request.content)
        requests.append((body, request.extensions["timeout"]["write"], len(request.content)))
        if isinstance(body["input"], list):
            encoded = body["input"][2]["data"]
            return httpx.Response(400, json={"error": {"status": "INVALID_ARGUMENT", "message":
                f"Unsupported image\nhttps://private.invalid/path key=hidden-value api_key=short Bearer sensitive fixture-only {encoded} "
                + "详情" * 100 + "结尾"}})
        return gemini_success(body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        ctx.judge.decisions.http = http
        assert await tagging.matter(ctx, batch, [event], cfg)
    (first, upload_timeout, request_size), (retry, text_timeout, _) = requests
    blocks = first["input"]
    assert base64.b64decode(blocks[2]["data"]) == png.read_bytes()
    assert retry == {**first, "input": blocks[0]["text"]}
    assert json.loads(retry["input"])["text"] == "图片说明"
    assert upload_timeout == pytest.approx(min(120, 20 + request_size / (512 * 1024)))
    assert text_timeout == 12
    assert not ctx.judge._circuit().consecutive_failures
    assert "HTTP 400，附件数=1，MIME=image/png，原因=INVALID_ARGUMENT" in caplog.text
    assert "详情=Unsupported image" in caplog.text
    assert all(value not in caplog.text for value in (
        "private.invalid", "hidden-value", "short", "sensitive", "fixture-only", blocks[2]["data"][:16], "结尾"))


@pytest.mark.parametrize("valid_media", [True, False])
async def test_gemini_400_retries_only_once_and_only_if_media_was_sent(ctx, monkeypatch, valid_media):
    cfg = gemini_config(ctx)
    monkeypatch.setenv(cfg.judges.api_key_env, "fixture-only")
    directory = media_dir(ctx)
    attachment = directory / "attachment.png"
    if valid_media:
        picture(attachment)
    else:
        attachment.write_bytes(b"This attachment is plain text.")
    batch, event = await receive(ctx, ctx.now(), attachment, text="文件说明")
    tagging.recognize(ctx, batch, [event])
    sent_media = []

    def handle(request):
        sent_media.append(isinstance(json.loads(request.content)["input"], list))
        return httpx.Response(400)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        ctx.judge.decisions.http = http
        with pytest.raises(AgentError, match="判断器拒绝了这次请求"):
            await tagging.matter(ctx, batch, [event], cfg)
    assert sent_media == ([True, False] if valid_media else [False])


@pytest.mark.parametrize("show_attachments", [False, True])
async def test_gemini_fallback_keeps_legacy_primary_projection(ctx, monkeypatch, show_attachments):
    cfg = gemini_config(ctx)
    judges = cfg.judges
    monkeypatch.setenv(judges.api_key_env, "fixture-only")
    gemini = JudgeRouteConfig(implementation="gemini_decisions", model=judges.model,
        endpoint=judges.endpoint, api_key_env=judges.api_key_env)
    judges.implementation, judges.model, judges.endpoint = "decisions", "legacy-fixture", "https://legacy.invalid/v1/decisions"
    judges.include_attachment_metadata = show_attachments
    directory, now = media_dir(ctx), ctx.now()
    await receive(ctx, now - timedelta(minutes=1), picture(directory / "prior.png"))
    raw_text = "<msg><appmsg><title>链接标题</title></appmsg></msg>"
    batch, event = await receive(ctx, now, picture(directory / "current.png"), text=raw_text)
    tagging.recognize(ctx, batch, [event])
    baseline = build_batch_questions(tagging.read_judge_context(ctx, batch, [event], cfg), judges).matter
    _, expected_legacy = build_request(baseline.ids, baseline.inputs, judges)
    judges.fallbacks = [gemini]
    calls = []

    def handle(request):
        calls.append(request.content)
        return httpx.Response(503) if request.url.path == "/v1/decisions" else gemini_success(json.loads(request.content))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        ctx.judge.decisions.http = http
        assert await tagging.matter(ctx, batch, [event], cfg)
    legacy, fallback = calls
    assert legacy == expected_legacy
    public = json.loads(json.loads(legacy)["input"])
    if show_attachments:
        assert public["attachments"] == "[图片：current.png]"
    else:
        assert "attachments" not in public and public["text"] == raw_text
    blocks = json.loads(fallback)["input"]
    assert [block["type"] for block in blocks] == ["text", "text", "image", "text", "image"]
    assert json.loads(blocks[0]["text"])["text"] == "[链接卡片：链接标题]"
    assert all(name in blocks[0]["text"] for name in ("prior.png", "current.png"))


async def test_media_selection_keeps_current_files_first_and_warns_about_omissions(ctx, caplog):
    cfg = gemini_config(ctx)
    directory, now = media_dir(ctx), ctx.now()
    prior = [picture(directory / f"recent-{i}.png", (i, 0, 0)) for i in range(6)]
    await receive(ctx, now - timedelta(minutes=2), *prior)
    current = [picture(directory / f"current-{i}.png", (0, i, 0)) for i in range(2)]
    missing = picture(directory / "missing.png")
    silk = directory / "message.silk"
    silk.write_bytes(b"\x02#!SILK_V3\x01\x02")
    oversized = directory / "large.pdf"
    with oversized.open("wb") as file:
        file.write(b"%PDF-1.7\n")
        file.truncate(media.GEMINI_PDF_BYTES + 1)
    batch, event = await receive(ctx, now, *current, missing, silk, oversized, text="语音已有转写")
    missing.rename(directory / "moved.png")
    tagging.recognize(ctx, batch, [event])
    context = tagging.read_judge_context(ctx, batch, [event], cfg)
    plan = build_batch_questions(context, cfg.judges).matter
    _, payload = build_request(plan.ids, plan.inputs, cfg.judges, gemini=True)
    blocks = json.loads(payload)["input"]
    selected = [base64.b64decode(block["data"]) for block in blocks[2::2]]
    assert selected == [path.read_bytes() for path in [*prior[-4:], *current]]
    public = json.loads(blocks[0]["text"])
    assert public["text"] == "语音已有转写"
    assert all(path.name in public["attachments"] for path in (missing, silk, oversized))
    assert "附件读取失败" in caplog.text and "格式不受支持或无法识别" in caplog.text
    assert "PDF 超过单文件上限 50000000 B" in caplog.text and "超过每批 6 个的选择上限" in caplog.text


def test_gemini_size_limit_counts_attribution_and_base64_bytes(ctx, tmp_path, monkeypatch, caplog):
    cfg = gemini_config(ctx)
    path = picture(tmp_path / "sample.png")
    attachment = media.AttachmentContext("image", path.name, "fil_test", path, tmp_path)
    inputs = {"text": "图解", "attachments": "[图片：sample.png]",
              "_media": (media.MediaInput(attachment, "本批 本人 "),)}
    _, fits = build_request(("matter",), inputs, cfg.judges, gemini=True)
    monkeypatch.setattr(media, "GEMINI_REQUEST_BYTES", len(fits))
    assert build_request(("matter",), inputs, cfg.judges, gemini=True)[1] == fits
    monkeypatch.setattr(media, "GEMINI_REQUEST_BYTES", len(fits) - 1)
    _, omitted = build_request(("matter",), inputs, cfg.judges, gemini=True)
    assert json.loads(json.loads(omitted)["input"]) == {"text": "图解", "attachments": "[图片：sample.png]"}
    assert "附件超出请求总上限" in caplog.text


@pytest.mark.parametrize("fmt", ["GIF", "WEBP", "PNG"])
def test_normalize_images_and_skip_corrupt(tmp_path, fmt, caplog):
    bad, large, animated, heavy = [tmp_path / name for name in ("bad", "large", "animated", "heavy")]
    bad.write_bytes(b"\x89PNG\r\n\x1a\ntruncated")
    Image.new("RGB", (3200, 1600), "green").save(large, "PNG")
    Image.new("RGB", (8, 8), "red").save(animated, fmt, save_all=True,
        append_images=[Image.new("RGB", (8, 8), "blue")], duration=100)
    Image.new("RGB", (1000, 800)).save(heavy, "BMP")
    assert heavy.stat().st_size > media.IMAGE_BYTES
    items = [media.MediaInput(media.AttachmentContext("image", path=p, root=tmp_path), "本批 ")
             for p in (bad, large, animated, heavy)]
    blocks = media.inline_content({"input": "说明"}, items)
    assert "跳过无法解码" in caplog.text
    assert len(blocks) == 7
    for block, size, fmt in zip(blocks[2::2], [(1568, 784), (8, 8), (1000, 800)], ["PNG", "PNG", "JPEG"], strict=True):
        with Image.open(BytesIO(base64.b64decode(block["data"]))) as image:
            assert image.size == size and image.format == fmt
            assert image.get_format_mimetype() == block["mime_type"]
            assert not getattr(image, "is_animated", False)
            if size == (8, 8):
                assert image.convert("RGB").getpixel((0, 0))[0] > 240


async def test_place_status_and_message_age_on_wire(ctx):
    cfg, now = gemini_config(ctx), ctx.now()
    cfg.judges.context_fields = ["history"]
    cfg.judges.include_message_times = True
    prior, earlier = await receive(ctx, now - timedelta(minutes=3), text="开课")
    batch, event = await receive(ctx, now, text="出发")
    tagging.recognize(ctx, batch, [event])

    def public():
        context = tagging.read_judge_context(ctx, batch, [event], cfg, evaluated_at=now)
        plan = build_batch_questions(context, cfg.judges).matter
        _, payload = build_request(plan.ids, plan.inputs, cfg.judges, gemini=True)
        return json.loads(json.loads(payload)["input"])

    assert "place_status" not in public()
    sent(ctx, batch.place_key, now - timedelta(minutes=2))
    for minutes, place in [(12, batch.place_key), (5, batch.place_key), (30, "other")]:
        begin = now - timedelta(minutes=minutes)
        followup.put(ctx, FollowUp(id=new_id("bat"), bat_id=new_id("bat"), place_key=place,
            question_evt_id=earlier.id, probability=.9, tier="normal", timeout_s=3600,
            started_at=begin, due_at=begin + timedelta(hours=1), created_at=begin))
    for trace, status in [(prior.id, "running"), (prior.id, "done"), ("elsewhere", "running")]:
        ctx.store.tasks.put(Task(id=new_id("tsk"), trace_id=trace, owner_node="director", title="工作",
                                 brief="内容", status=status, updated_at=now))
    result = public()
    assert result["place_status"] == {"pending_followups": {"count": 2, "oldest_ago": "12m"},
                                      "active_tasks": 1, "assistant_last_spoke_ago": "2m"}
    assert "3m前" in result["history"] and "刚刚" in result["text"]
    assert result["last_message_at"] == result["evaluated_at"]


async def test_missing_place_query_does_not_block_decision(ctx, monkeypatch, caplog):
    cfg, now = gemini_config(ctx), ctx.now()
    batch, event = await receive(ctx, now - timedelta(minutes=3), text="消息")
    tagging.recognize(ctx, batch, [event])
    from hypo_agent.switchboard.batching import Batching
    monkeypatch.delattr(Batching, "last_spoke")
    context = tagging.read_judge_context(ctx, batch, [event], cfg, evaluated_at=now)
    inputs = build_batch_questions(context, cfg.judges).matter.inputs
    assert "place_status" not in inputs and "assistant_last_spoke_ago 不可用" in caplog.text
    assert inputs["message_times"][0].endswith("3m前")


def test_image_without_pillow_preserves_signature_behavior(tmp_path, monkeypatch):
    path = picture(tmp_path / "picture.png")
    monkeypatch.setattr(media, "Image", None)
    item = media.MediaInput(media.AttachmentContext("image", path=path, root=tmp_path), "本批 ")
    blocks = media.inline_content({"input": "说明"}, [item])
    assert base64.b64decode(blocks[2]["data"]) == path.read_bytes()


@pytest.mark.parametrize(("brand", "mime"), [(b"heic", "image/heic"), (b"mif1", "image/heif")])
def test_heif_without_decoder_passes_only_within_budget(tmp_path, monkeypatch, brand, mime):
    # An ISO BMFF file-type box exercises the real detector and missing-codec path.
    data = b"\x00\x00\x00\x14ftyp" + brand + bytes(4) + brand
    path = tmp_path / "picture.dat"
    path.write_bytes(data)
    item = media.MediaInput(media.AttachmentContext("image", path=path, root=tmp_path), "本批 ")
    monkeypatch.setattr(media, "IMAGE_BYTES", len(data))
    block = media.inline_content({"input": "说明"}, [item])[2]
    assert block["mime_type"] == mime and base64.b64decode(block["data"]) == data
    path.write_bytes(data + b"x")
    assert media.inline_content({"input": "说明"}, [item]) == "说明"


@pytest.mark.parametrize("header", [b"\xff\xd8\xff", b"GIF89a", b"RIFF0000WEBP", b"BM", b"II*\x00"])
def test_invalid_native_images_are_not_passed_through(tmp_path, header):
    path = tmp_path / "broken"
    path.write_bytes(header)
    item = media.MediaInput(media.AttachmentContext("image", path=path, root=tmp_path), "本批 ")
    assert media.inline_content({"input": "说明"}, [item]) == "说明"


def test_small_jpeg_orientation_is_applied():
    original = Image.new("RGB", (12, 8), "green")
    exif = original.getexif()
    exif[0x0112] = 6
    data = BytesIO()
    original.save(data, "JPEG", exif=exif)
    encoded, mime = media._normalize_image(data.getvalue(), "image/jpeg")
    with Image.open(BytesIO(encoded)) as result:
        assert result.size == (8, 12) and result.getexif().get(0x0112, 1) == 1
        assert mime == result.get_format_mimetype() == "image/jpeg"


def test_large_png_can_stay_lossless_after_resize():
    original = Image.new("RGB", (2000, 1000), "green")
    data = BytesIO()
    original.save(data, "PNG", compress_level=0)
    assert data.tell() > media.IMAGE_BYTES
    encoded, mime = media._normalize_image(data.getvalue(), "image/png")
    with Image.open(BytesIO(encoded)) as result:
        assert result.size == (1568, 784) and len(encoded) <= media.IMAGE_BYTES
        assert mime == result.get_format_mimetype() == "image/png"


@pytest.mark.parametrize("budget", [2_000_000, 250_000])
def test_noisy_image_jpeg_fits_even_after_quality_retries(monkeypatch, budget):
    import random
    edge = media.IMAGE_EDGE
    noise = Image.frombytes("RGB", (edge, edge), random.Random(42).randbytes(edge * edge * 3))
    first = BytesIO()
    noise.save(first, "JPEG", quality=90)
    assert first.tell() > budget
    source = BytesIO()
    noise.save(source, "BMP")
    monkeypatch.setattr(media, "IMAGE_BYTES", budget)
    encoded, mime = media._normalize_image(source.getvalue(), "image/bmp")
    with Image.open(BytesIO(encoded)) as result:
        assert len(encoded) <= budget and mime == result.get_format_mimetype() == "image/jpeg"
        assert (result.width < edge) == (budget == 250_000)


@pytest.mark.parametrize("status", [400, 413, 422])
@pytest.mark.parametrize("echo", [
    r'access_token=s123 client_secret=s123 password="my pass" auth=jpeg X-Credential=png passwd="quota exceeded"',
    r'{\"api_key\":\"short123\",\"text\":\"聊天原文 image/webp\"}',
    '{"text":"聊天原文","history":[{"text":"quota exceeded"}]}',
    '"聊天原文 image/webp ' + 'private ' * 20 + '"',
    '聊天原文 不要写入日志',
    'text: quota exceeded 1234x1234 image/jpeg',
])
def test_rejection_only_keeps_diagnostics(status, echo):
    message = f"Invalid JSON at input[2].inline_data.mime_type image/heic 3000x2000: {echo}"
    response = httpx.Response(status, json={"error": {"message": message, "status": "INVALID_ARGUMENT"}})
    assert _gemini_rejection(response) == (
        "INVALID_ARGUMENT，详情=Invalid JSON input[2].inline_data.mime_type image/heic 3000x2000")
