import httpx
import pytest
from hypo_agent.schema import AgentError, OwnerTarget, SendContent, SendDetail


@pytest.mark.asyncio
async def test_unresolved_destination_uses_none_instead_of_invented_entity(ctx, make_send, monkeypatch):
    def missing(request):
        raise AgentError("not_found", "未配置通知接收场所")
    monkeypatch.setattr(ctx.gate, "resolve_target", missing)
    request = make_send(kind="notify_owner", target=OwnerTarget(owner_tier="info"))
    assert (await ctx.outbound.send(request)).status == "failed"
    entry = next(entry for entry in ctx.store.journal.list() if entry.module == "A4")
    detail = SendDetail.model_validate(entry.detail)
    assert detail.channel is None and detail.place is None
    assert detail.adapter_response is None and detail.error.code == "not_found"
    assert detail.attempt == 0


@pytest.mark.asyncio
async def test_missing_attachment_is_local_error_not_adapter_response(ctx, make_send, adapter):
    request = make_send(content=[SendContent(type="file", file_id="fil_absent")])
    methods = []
    def handle(req):
        methods.append(req.method)
        return httpx.Response(200, json={"can_send_file": True})
    adapter(handle)
    assert (await ctx.outbound.send(request)).status == "failed"
    entries = [entry for entry in ctx.store.journal.list() if entry.module == "A4"]
    detail = SendDetail.model_validate(entries[-1].detail)
    assert methods == ["GET"]
    assert detail.adapter_response is None and detail.error.code == "not_found"
    assert detail.content[0].file_id == "fil_absent" and detail.content[0].path is None
