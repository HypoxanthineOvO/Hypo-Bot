import httpx
import pytest


@pytest.mark.asyncio
async def test_default_ctx_never_uses_real_http_transport(ctx, adapter_mock, monkeypatch):
    async def real_network_forbidden(*args, **kwargs):
        raise AssertionError("单元测试不应触发真实 HTTP 连接")
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", real_network_forbidden)
    endpoint = next(c.endpoint for c in ctx.config.current.channels.channels if c.id == "sim_qq")
    body = {"snd_id": "snd_fixture", "place_id": "project-group",
            "content": [{"type": "text", "text": "仅在内存发送"}]}
    status = await ctx.http.get(endpoint + "/v1/send/snd_fixture")
    assert status.json() == {"state": "not_seen"}
    first = await ctx.http.post(endpoint + "/v1/send", json=body)
    second = await ctx.http.post(endpoint + "/v1/send", json=body)
    assert first.status_code == 200 and first.json() == second.json()
    status = await ctx.http.get(endpoint + "/v1/send/snd_fixture")
    assert status.json() == {"state": "sent", **first.json()}
    capabilities = (await ctx.http.get(endpoint + "/v1/capabilities")).json()
    assert capabilities["can_send"] and not capabilities["read_only"]
    health = (await ctx.http.get(endpoint + "/v1/health")).json()
    assert health["ok"] and health["last_sent_at"]
    assert len(adapter_mock.sent) == 1
    assert [request.method for request in adapter_mock.requests] == ["GET", "POST", "POST", "GET", "GET", "GET"]
    with pytest.raises(httpx.ConnectError, match="未登记"):
        await ctx.http.get("http://unregistered.invalid/unexpected")


@pytest.mark.asyncio
async def test_mock_adapter_rejects_conflicts_and_read_only_channels(ctx, adapter_mock):
    channels = {c.id: c.endpoint for c in ctx.config.current.channels.channels}
    body = {"snd_id": "snd_fixture", "place_id": "group", "content": [{"type": "text", "text": "第一条"}]}
    await ctx.http.post(channels["sim_qq"] + "/v1/send", json=body)
    conflict = await ctx.http.post(channels["sim_qq"] + "/v1/send", json={**body, "place_id": "other"})
    assert conflict.status_code == 409 and conflict.json()["code"] == "duplicate"
    refused = await ctx.http.post(channels["sim_wechat_owner"] + "/v1/send", json=body)
    assert refused.status_code == 403 and refused.json()["code"] == "forbidden"
    other = await ctx.http.post(channels["sim_tg"] + "/v1/send", json=body)
    assert other.status_code == 200 and len(adapter_mock.sent) == 2


@pytest.mark.asyncio
async def test_mock_adapter_keeps_expanded_file_metadata_and_topic(ctx, adapter_mock):
    endpoint = next(c.endpoint for c in ctx.config.current.channels.channels if c.id == "sim_qq")
    body = {"snd_id": "snd_expanded", "place_id": "project-group", "topic": "ideas", "content": [
        {"type": "file", "file_id": "fil_report", "path": "sim_qq/report.txt", "name": "报告.txt",
         "mime": "text/plain", "size": 16}]}
    response = await ctx.http.post(endpoint + "/v1/send", json=body)
    assert response.status_code == 200
    payload = next(iter(adapter_mock.sent.values()))[0]
    assert payload.topic == "ideas"
    assert payload.content[0].path == "sim_qq/report.txt" and payload.content[0].name == "报告.txt"
    changed = await ctx.http.post(endpoint + "/v1/send", json={**body, "topic": "other"})
    assert changed.status_code == 409
