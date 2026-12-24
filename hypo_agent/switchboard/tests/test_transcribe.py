import json
from unittest.mock import AsyncMock
import httpx
import pytest
from hypo_agent.schema import Event, FileRef, Place, Sender, Content, new_id
from .helpers import mock_effects, pump


def voice_batch(ctx, owner=False, parts=1):
    event = Event(id=new_id("evt"), kind="message", dedup_key=new_id("evt"),
        occurred_at=ctx.now(), received_at=ctx.now(), channel_id="sim_wechat" if owner else "sim_qq",
        seen_from="assistant", from_self=False, bat_id="pending",
        place=Place(id="owner-direct" if owner else "project-group", kind="direct" if owner else "group", title="语音测试"),
        sender=Sender(account="owner-wx" if owner else "junior-qq", display_name="测试发言人"))
    for index in range(parts):
        file = FileRef(id=new_id("fil"), path=f"audio/{index}.ogg", name="语音", mime="audio/ogg", size=10, origin=event.id)
        ctx.store.files.put(file)
        event.content.append(Content(type="voice", file_id=file.id))
    batch = ctx.switchboard.assign(event)
    event.bat_id = batch.id
    with ctx.store.transaction():
        ctx.store.events.put(event)
        ctx.store.batches.put(batch)
    if batch.status == "open":
        ctx.switchboard.close(batch, "window")
    return ctx.store.batches.require(batch.id)


@pytest.mark.asyncio
async def test_transcribe_uses_file_path_and_merges_parts(ctx):
    mock_effects(ctx)
    ctx.config.current.transcribe.endpoint = "https://transcribe.invalid"
    calls = []
    def handle(request):
        calls.append(json.loads(request.content))
        assert request.url.path == "/v1/transcribe"
        return httpx.Response(200, json={"text": "GPU 进展"})
    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    batch = await pump(ctx, voice_batch(ctx, parts=2))
    event = ctx.store.events.require(batch.event_ids[0])
    root = (ctx.store.path / "files").resolve()
    assert calls == [{"path": str(root / "audio/0.ogg")}, {"path": str(root / "audio/1.ogg")}]
    assert event.enrich.transcript.status == "ok" and event.enrich.transcript.text == "GPU 进展\nGPU 进展"
    assert batch.tags.matter.category == "question"


@pytest.mark.asyncio
async def test_transcribe_accepts_absolute_path_and_rejects_escape(ctx):
    from hypo_agent.switchboard.transcribe import resolve_audio_path
    from hypo_agent.schema import AgentError

    root = (ctx.store.path / "files").resolve()
    abs_path = root / "wechat" / "clip.wav"
    assert resolve_audio_path(ctx, str(abs_path)) == abs_path.resolve()
    assert resolve_audio_path(ctx, "wechat/clip.wav") == abs_path.resolve()
    for bad in ("../secret.ogg", "/etc/passwd", ""):
        with pytest.raises(AgentError) as exc_info:
            resolve_audio_path(ctx, bad)
        assert exc_info.value.error.code == "invalid_request"


@pytest.mark.asyncio
async def test_transcribe_disabled_marks_failed_and_prompts_owner(ctx):
    mock_effects(ctx)
    ctx.config.current.transcribe.mode = "disabled"
    ctx.config.current.transcribe.endpoint = "https://transcribe.invalid"
    def handle(_request):
        raise AssertionError("mode=disabled must not call HTTP transcribe endpoint")
    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    ctx.judge.judge = AsyncMock(side_effect=AssertionError("disabled 语音不能盲判空文本"))
    batch = await pump(ctx, voice_batch(ctx, owner=True))
    event = ctx.store.events.require(batch.event_ids[0])
    assert event.enrich.transcript.status == "failed"
    assert not ctx.judge.judge.called
    assert ctx.gate.submit.call_args.args[0].content[0].text == "这条语音没听清，请再说一遍或打字"


@pytest.mark.asyncio
async def test_transcribe_native_rejects_unsupported_judge_or_format(ctx):
    mock_effects(ctx)
    ctx.config.current.transcribe.mode = "native"
    ctx.config.current.transcribe.endpoint = "https://transcribe.invalid"
    # Fake judge does not support native audio -> must fail explicitly and fall back to owner prompt.
    def handle(_request):
        raise AssertionError("mode=native must not call HTTP transcribe endpoint")
    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    batch = await pump(ctx, voice_batch(ctx, owner=True))
    event = ctx.store.events.require(batch.event_ids[0])
    assert event.enrich.transcript.status == "failed"
    assert ctx.gate.submit.call_args.args[0].content[0].text == "这条语音没听清，请再说一遍或打字"


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [False, True])
async def test_transcribe_failure_has_two_distinct_paths(ctx, owner):
    mock_effects(ctx)
    ctx.config.current.transcribe.endpoint = "https://transcribe.invalid"
    ctx.config.current.transcribe.retries = 1
    ctx.config.current.runtime.retry_interval_s = 0
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(503, json={"code": "unavailable", "message": "临时不可用", "retryable": True})
    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    ctx.judge.judge = AsyncMock(side_effect=AssertionError("未转写的语音不能下结论"))
    batch = await pump(ctx, voice_batch(ctx, owner=owner))
    assert batch.status == "done" and len(calls) == 2
    assert ctx.store.events.require(batch.event_ids[0]).enrich.transcript.status == "failed"
    assert not ctx.judge.judge.called and not ctx.runtime.deliver.called
    if owner:
        assert ctx.gate.submit.call_args.args[0].content[0].text == "这条语音没听清，请再说一遍或打字"
    else:
        assert batch.tags.matter.category == "untranscribed" and not ctx.gate.submit.called
