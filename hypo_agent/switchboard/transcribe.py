import asyncio
import httpx
from hypo_agent.schema import AgentError, Error, Transcript
from .state import complete, identify


async def transcribe_one(ctx, batch, event, cfg):
    parts = []
    for content in event.content:
        if content.type != "voice":
            continue
        file = ctx.store.files.get(content.file_id) if content.file_id else None
        if not cfg.transcribe.endpoint or not file:
            raise AgentError("unavailable", "语音附件或转写插件尚未就绪", False)
        endpoint = cfg.transcribe.endpoint.rstrip("/")
        if not endpoint.endswith("/v1/transcribe"):
            endpoint += "/v1/transcribe"
        try:
            response = await ctx.http_for(endpoint).post(endpoint, json={"path": file.path})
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
    failed_owner = False
    has_voice = False
    for event in events:
        if not any(c.type == "voice" for c in event.content):
            continue
        has_voice = True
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
