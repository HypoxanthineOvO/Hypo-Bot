import json
import httpx
import pytest
from hypo_agent.schema import FileRef, OwnerTarget, SendContent, SendDetail


def details(ctx, request):
    entries = [entry for entry in ctx.store.journal.list(trace_id=request.trace_id)
               if entry.module == "A4" and entry.action == "send" and entry.refs.snd_id == request.id]
    return [SendDetail.model_validate(entry.detail) for entry in entries]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,prefix", [("say", "snd_ack_"), ("notify_owner", "snd_notice_"),
                                         ("notify_owner", "snd_digest_")])
async def test_core_sends_record_actual_expanded_wire_and_names(ctx, make_send, adapter, monkeypatch, kind, prefix):
    ctx.store.files.put(FileRef(id="fil_details", path="project/report.txt", name="进展.txt",
        mime="text/plain", size=12, labels=[], origin="cap_test"))
    request = make_send(kind=kind, target=OwnerTarget(owner_tier="info", topic="项目进展"), content=[
        SendContent(type="text", text="附上进展"), SendContent(type="file", file_id="fil_details")])
    request.id = prefix + "details"
    monkeypatch.setattr(ctx.gate, "resolve_target", lambda r: ["sim_qq:project-group"])
    monkeypatch.setattr(ctx.gate, "resolve_topic", lambda r, route: "projects")
    wire = []
    def handle(req):
        if req.method == "GET":
            return httpx.Response(200, json={"supports_topics": True})
        wire.append(json.loads(req.content))
        return httpx.Response(200, json={"channel_message_id": "actual-message"})
    adapter(handle)
    assert (await ctx.outbound.send(request)).status == "sent"
    recorded = details(ctx, request)
    assert recorded[0].channel.model_dump() == {"id": "sim_qq", "name": "QQ·助手"}
    assert recorded[0].place.model_dump() == {"id": "sim_qq:project-group", "name": "GPU 项目群"}
    assert recorded[0].content[1].name == "进展.txt"
    assert recorded[0].adapter_response is None
    attempt = next(item for item in recorded if item.phase == "attempt")
    assert attempt.topic == "projects"
    assert [item.model_dump(mode="json") for item in attempt.content] == wire[0]["content"]
    assert recorded[-1].adapter_response == {"channel_message_id": "actual-message",
        "confirmed": True, "note": "渠道已确认收到"}
    assert recorded[-1].attempt == 1 and recorded[-1].round == 1
    assert recorded[-1].status == "sent"


@pytest.mark.asyncio
async def test_retry_details_preserve_each_attempt_error_and_round(ctx, make_send, adapter):
    request = make_send()
    ctx.store.db.execute("INSERT INTO meta(key,value) VALUES(?,?)", ("send_round:" + request.id,
        json.dumps({"number": 2, "start_attempts": 3})))
    request.attempts = 3
    posts = []
    error = {"code": "rate_limited", "message": "适配器限流，请稍后再试", "retryable": True, "retry_after_s": 2}
    async def pause(_):
        pass
    ctx.outbound.pause = pause
    def handle(req):
        if req.url.path.endswith(request.id):
            return httpx.Response(200, json={"state": "not_seen"})
        if req.method == "GET":
            return httpx.Response(200, json={"can_send": True})
        posts.append(req)
        return httpx.Response(429, json=error) if len(posts) == 1 else httpx.Response(200, json={"channel_message_id": "done"})
    adapter(handle)
    assert (await ctx.outbound.send(request)).status == "sent"
    recorded = details(ctx, request)
    failure = next(item for item in recorded if item.adapter_response == error)
    assert failure.attempt == 4 and failure.round == 2 and failure.round_attempt == 1
    assert recorded[-1].attempt == 5 and recorded[-1].round_attempt == 2
    assert recorded[-1].adapter_response == {"channel_message_id": "done",
        "confirmed": True, "note": "渠道已确认收到"}
