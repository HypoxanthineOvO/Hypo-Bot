import asyncio
from pathlib import Path
import httpx
from hypo_agent.schema import AgentError, Error, Transcript
from .state import complete, identify
from .tagging import can_judge_voice


def resolve_audio_path(ctx, raw_path: str) -> Path:
    """Resolve a stored relative (or already-absolute) audio file path within ``<store>/files``."""
    if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
        raise AgentError("invalid_request", "语音文件路径无效", False)
    root = (ctx.store.path / "files").resolve()
    candidate = Path(raw_path).expanduser()
    resolved = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
    if not resolved.is_relative_to(root):
        raise AgentError("invalid_request", "语音文件路径超出允许目录", False)
    return resolved


async def transcribe_one(ctx, batch, event, cfg):
    parts = []
    for content in event.content:
        if content.type != "voice":
            continue
        file = ctx.store.files.get(content.file_id) if content.file_id else None
        if not cfg.transcribe.endpoint or not file:
            raise AgentError("unavailable", "语音附件或转写插件尚未就绪", False)
        audio_path = resolve_audio_path(ctx, file.path)
        endpoint = cfg.transcribe.endpoint.rstrip("/")
        if not endpoint.endswith("/v1/transcribe"):
            endpoint += "/v1/transcribe"
        try:
            response = await ctx.http_for(endpoint).post(endpoint, json={"path": str(audio_path)})
        except httpx.TimeoutException as exc:
            raise AgentError("timeout", "语音转写超时", True) from exc
        except httpx.RequestError as exc:
            raise AgentError("unavailable", "语音转写插件无法连接", True) from exc
        try:
            data = response.json()
            if response.status_code >= 400:
                error = Error.model_validate(data)
                exc = AgentError(error.code, "语音转写没有完成", error.retryable)
                exc.error.retry_after_s = error.retry_after_s
                raise exc
            if not isinstance(data["text"], str) or not data["text"].strip():
                raise ValueError("转写文字为空")
            parts.append(data["text"])
        except (KeyError, ValueError, TypeError) as exc:
            raise AgentError("invalid_request", "语音转写结果格式不符") from exc
    return "\n".join(parts)


async def transcribe(ctx, batch, events, cfg):
    mode = getattr(cfg.transcribe, "mode", "http")
    has_voice = any(c.type == "voice" for event in events for c in event.content)
    if mode == "disabled":
        failed_owner = False
        if has_voice:
            for event in events:
                if not any(c.type == "voice" for c in event.content):
                    continue
                if not (event.enrich.transcript and event.enrich.transcript.status == "ok"):
                    event.enrich.transcript = Transcript(status="failed")
                    ctx.store.events.put(event)
                _, owner, addressed = identify(ctx, event)
                failed_owner |= owner and addressed
        complete(ctx, batch, "A2", "已关闭语音转写" if has_voice else "无语音", outcome="skipped")
        return failed_owner
    if mode == "native":
        failed_owner = False
        unsupported = False
        if has_voice:
            for event in events:
                voice_parts = [c for c in event.content if c.type == "voice"]
                if not voice_parts:
                    continue
                if event.enrich.transcript and event.enrich.transcript.status == "ok":
                    continue
                if not await can_judge_voice(ctx, cfg.judges, voice_parts):
                    unsupported = True
                    event.enrich.transcript = Transcript(status="failed")
                    ctx.store.events.put(event)
                    ctx.log(batch.id, "A2", "error", "直通原生音频不可用或格式不受支持", outcome="failed",
                            evt_id=event.id, config_version=batch.config_version, detail={"mode": "native"})
                    _, owner, addressed = identify(ctx, event)
                    failed_owner |= owner and addressed
        summary = (
            "直通原生音频不可用或格式不受支持" if unsupported else "已配置直通原生音频模型"
        ) if has_voice else "无语音"
        complete(ctx, batch, "A2", summary, outcome="failed" if unsupported else "skipped")
        return failed_owner
    failed_owner = False
    for event in events:
        if not any(c.type == "voice" for c in event.content):
            continue
        if event.enrich.transcript and event.enrich.transcript.status in ("ok", "failed"):
            failed = event.enrich.transcript.status == "failed"
        else:
            event.enrich.transcript = Transcript(status="pending")
            ctx.store.events.put(event)
            failed = False
            for attempt in range(cfg.transcribe.retries + 1):
                try:
                    text = await transcribe_one(ctx, batch, event, cfg)
                    event.enrich.transcript = Transcript(status="ok", text=text)
                    break
                except AgentError as exc:
                    ctx.log(batch.id, "A2", "error", "这条语音未能转成文字", outcome="failed",
                        evt_id=event.id, config_version=batch.config_version, detail={"code": exc.error.code})
                    if not exc.error.retryable or attempt == cfg.transcribe.retries:
                        event.enrich.transcript = Transcript(status="failed")
                        failed = True
                        break
                    delay = exc.error.retry_after_s or cfg.runtime.retry_interval_s * 2 ** attempt
                    await asyncio.sleep(delay)
            ctx.store.events.put(event)
        _, owner, addressed = identify(ctx, event)
        failed_owner |= failed and owner and addressed
    transcripts = [e.enrich.transcript for e in events if any(c.type == "voice" for c in e.content)]
    summary = None
    if not has_voice:
        summary = "无语音"
    elif all(t and t.status == "ok" for t in transcripts):
        summary = "语音已转写"
    elif any(t and t.status == "ok" for t in transcripts):
        summary = "部分语音已转写"
    complete(ctx, batch, "A2", summary, outcome="ok" if has_voice else "skipped")
    return failed_owner
