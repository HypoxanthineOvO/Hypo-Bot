import httpx
import pytest

from hypo_agent.config.models import Channel
from hypo_agent.schema import PlaceCard, ToolInvocation
from .conftest import client
from .test_assistant_send import make_send_app


@pytest.mark.parametrize("kind", ["file", "saved", "pack"])
async def test_sticker_source_uses_send_task_contract_and_idempotency(tmp_path, fake, kind):
    app, _ = make_send_app(tmp_path, fake.url)
    binding, _ = app.state.adapter.bindings["wechat"]
    binding.allow_send_files = kind == "file"
    if kind == "file":
        image = tmp_path / "thinking.gif"
        image.write_bytes(b"GIF89a\x01\x00\x01\x00\x00\x00\x00")
        part = {"local_path": str(image), "name": "thinking.gif", "mime": "image/gif"}
        expected = {"path": str(image), "filename": "thinking.gif", "mediaType": "image/gif"}
    else:
        source = {"kind": kind, "stickerId": "sticker-123"}
        if kind == "pack":
            source["packId"] = "pack-123"
        part = expected = {"source": source}
    payload = {"snd_id": "snd_sticker", "place_id": "filehelper", "content": [{"type": "sticker", **part}]}
    key = "wechat:snd_sticker:sticker:0"
    fake.state.send_sequences[key] = ["queued", "sent"]
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        for _ in range(2):
            response = await api.post("/wechat/v1/send", json=payload)
            assert response.status_code == 200
            assert response.json() == {"channel_message_id": "wxmsg_sndtask_1"}
    assert fake.state.send_calls == [{"account": "wechat", "idempotency_key": key,
                                     "targetId": "filehelper", "kind": "sticker", **expected}]


async def test_sticker_review_stops_without_reposting(tmp_path, fake):
    app, _ = make_send_app(tmp_path, fake.url)
    key = "wechat:snd_review_sticker:sticker:0"
    fake.state.send_sequences[key] = ["queued", "needs_review", "needs_review"]
    payload = {"snd_id": "snd_review_sticker", "place_id": "filehelper",
               "content": [{"type": "sticker", "source": {"kind": "saved", "stickerId": "example"}}]}
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        first = await api.post("/wechat/v1/send", json=payload)
        assert first.status_code == 409 and not first.json()["retryable"]
        assert "需人工核对" in first.json()["message"]
        assert app.state.adapter.diagnostics("wechat")["needs_review_ids"] == [payload["snd_id"]]
        requests = len(fake.state.requests)
        assert (await api.get("/wechat/v1/send/snd_review_sticker")).json() == first.json()
        assert (await api.post("/wechat/v1/send", json=payload)).json() == first.json()
        assert len(fake.state.requests) == requests
    assert [entry["idempotency_key"] for entry in fake.state.send_calls] == [key]


async def test_outbox_file_sticker_reaches_upstream_through_real_adapter(ctx, active_delivery, tmp_path, fake):
    app, _ = make_send_app(tmp_path, fake.url)
    app.state.adapter.bindings["wechat"][0].allow_send_files = True
    ctx.config.current.channels.channels.append(Channel(id="wechat", endpoint="http://adapter/wechat",
        token="core-assistant", seen_from="assistant", self_account="test-assistant"))
    ctx.config.current.gate.enforce_label_levels = False
    place = "wechat:filehelper"
    ctx.store.places.put(PlaceCard(place_key=place, title="文件传输助手", kind="direct", speak_policy="authorized"))
    node, delivery = active_delivery
    image = tmp_path / "sample.gif"
    data = b"GIF89a\x01\x00\x01\x00\x00\x00\x00"
    image.write_bytes(data)

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app))
    async with app.router.lifespan_context(app):
        result = await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="sticker-file",
            name="outbox.send", arguments={"target": {"place": place},
                "content": [{"type": "sticker", "local_path": str(image)}]}))
    assert result["status"] == "sent"
    sent, = fake.state.send_calls
    assert sent["path"].startswith(str(ctx.store.path / "files"))
    assert sent["kind"] == "sticker" and sent["mediaType"] == "image/gif"
    (part,) = ctx.store.sends.require(result["snd_id"]).content
    assert (ctx.store.path / "files" / ctx.store.files.require(part.file_id).path).read_bytes() == data
