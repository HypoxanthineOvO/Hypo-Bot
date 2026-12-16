import asyncio
import hashlib
import re
from io import BytesIO

from PIL import Image
import pytest

from adapters.wechat.tests.fake_hypo_wechat import agent_message
from hypo_agent.schema import AgentError, SendContent
from hypo_agent.stickers.cloud import CloudIndex
from .test_contact_requests import invoke, new_delivery, wechat
from .test_wechat_stage1 import setup_turn
from .test_wechat_query import GROUP, KEY


async def receive(ctx, adapter, upstream):
    stream = BytesIO()
    Image.new("RGBA", (768, 512), (80, 50, 30, 100)).save(stream, format="PNG")
    data = stream.getvalue()
    message = dict(agent_message(8, GROUP, "friend", None), kind="sticker")
    upstream.attachments["wechat", "up-8"] = [
        dict(id="asset-8", kind="sticker", variant="original", status="available", mimeType="image/png")]
    upstream.attachment_content["wechat", "asset-8"] = data
    upstream.add_event("wechat", message)
    await adapter.step()
    await asyncio.gather(*ctx.stickers.capture_tasks)
    event, = ctx.store.events.list(dedup_key="wechat:up-8")
    catalog = ctx.stickers.catalog()
    sticker, = catalog.read().stickers
    assert not upstream.sticker_calls
    assert catalog.file_path(sticker.source).read_bytes() == data
    assert sticker.md5 == hashlib.md5(data).hexdigest()
    assert (sticker.origin_account, sticker.origin_message_id, sticker.origin_asset_id) == ("wechat", "up-8", "asset-8")
    return event, catalog, sticker


def runner(ctx, node, delivery):
    async def run(action, **kwargs):
        result = await invoke(ctx, node, delivery, "capability.call", action + str(kwargs),
                              dict(capability_id="stickers.cloud", args=dict(action=action, **kwargs)))
        return result["data"]
    return run


async def test_collection_and_fast_send(ctx, wechat):
    adapter, upstream = wechat
    node, delivery = setup_turn(ctx)
    run = runner(ctx, node, delivery)
    listing = await invoke(ctx, node, delivery, "capability.list", "list", {"query": "stickers.cloud"})
    assert listing["capabilities"][0]["gate"] == "free"
    event, catalog, sticker = await receive(ctx, adapter, upstream)
    result = await run("save", evt_id=event.id)
    assert result["saved"] and result["matched"] == 1
    assert upstream.sticker_calls[0][1]["source"] == dict(kind="message", messageId="up-8", assetId="asset-8")
    assert any("/jobs/sticker-" in path for _, path, _ in upstream.requests)
    saved = list(upstream.saved)
    assert (await run("reconcile"))["quota"] == 250
    assert upstream.saved == saved
    assert upstream.sticker_calls[-1][1] == {"scope": "all"}
    with catalog.edit() as entries:
        entries.append(sticker.model_copy(update={"id": "private", "scopes": ["elsewhere"]}))
    caps = adapter.capabilities("wechat")
    def resolve(identifier):
        return ctx.stickers.resolve(SendContent(type="sticker", sticker_id=identifier), KEY, caps=caps)
    with pytest.raises(AgentError, match="使用范围"):
        resolve("private")
    assert resolve(sticker.id).source.stickerId == sticker.md5
    assert not any("/stickers/saved/" in path or "/media/" in path for _, path, _ in upstream.requests)
    assert [s.id for s in ctx.stickers.screening(KEY, ctx.stickers.settings(), files=False, caps=caps)] == [sticker.id]
    assert CloudIndex.read(catalog).lookup("other", catalog.file_path(sticker.source), sticker.sha256) is None
    revision = upstream.revision
    assert re.fullmatch("[0-9a-f]{64}", revision)
    await run("move", sticker_id=sticker.md5)
    assert upstream.sticker_calls[-1] == ("PATCH", {"position": {"afterId": None}}, f'"{revision}"')
    revision = upstream.revision
    await run("remove", sticker_id=sticker.md5)
    assert upstream.sticker_calls[-1] == ("DELETE", None, f'"{revision}"')
    assert resolve(sticker.id).local_path
    upstream.packs = [{"id": "p", "items": [{"id": sticker.md5, "original": None}]}]
    upstream.requests.clear()
    for _ in range(4):
        upstream.add_event("wechat", type_="sticker-collections.changed")
    await adapter.step()
    assert adapter.cloud_workers
    await asyncio.gather(*adapter.cloud_workers.values())
    assert sum(path.endswith("/stickers/saved") for _, path, _ in upstream.requests) == 1
    assert resolve(sticker.id).source.packId == "p"
    (catalog.root / "cloud_index.json").write_text("{")
    assert resolve(sticker.id).local_path


@pytest.mark.parametrize("mode", ["cross", "same", "full", "rejected"])
async def test_catalog_save_and_quota(ctx, wechat, mode):
    adapter, upstream = wechat
    run = runner(ctx, *setup_turn(ctx))
    _, catalog, sticker = await receive(ctx, adapter, upstream)
    if mode == "cross":
        with catalog.edit() as entries:
            entries[0].origin_account = "wechat-local"
    if mode == "full":
        (adapter.config_dir / "stickers.yaml").write_text("cloud_saved_quota: 1")
        upstream.saved.append({"id": "a" * 32, "original": None})
    upstream.sticker_full = mode == "rejected"
    result = await run("save", sticker_id=sticker.id)
    if mode in ("full", "rejected"):
        assert not result["saved"] and "保留本地" in result["message"]
        assert not any(method == "DELETE" for method, _, _ in upstream.requests)
        if mode == "full":
            assert not upstream.sticker_calls and upstream.saved[0]["id"] == "a" * 32
    else:
        assert result["saved"]
        assert upstream.sticker_calls[0][1]["source"]["kind"] == ("file" if mode == "cross" else "message")
    assert catalog.file_path(sticker.source).is_file()


async def test_custom_hd_png_and_download(ctx, wechat):
    adapter, upstream = wechat
    node, delivery = setup_turn(ctx)
    catalog = ctx.stickers.catalog()
    path = catalog.root / "custom/face.png"
    path.parent.mkdir(parents=True)
    Image.new("RGBA", (1024, 180), (20, 10, 90, 129)).save(path)
    original = path.read_bytes()
    await invoke(ctx, node, delivery, "capability.call", "register", dict(capability_id="stickers.register",
        args=dict(sticker_id="face", path="custom/face.png", usage_note="问候", literal="笑脸", scopes=[KEY])))
    result = await runner(ctx, node, delivery)("save", sticker_id="face")
    sid = hashlib.md5(original).hexdigest()
    assert result["saved_id"] == sid
    assert upstream.sticker_calls[0][1] == {"source": {"kind": "file", "path": str(path)}}
    assert upstream.saved == [{"id": sid, "original": None}]
    upstream.attachment_content["wechat", "original"] = original
    endpoint = "http://adapter/wechat/v1/wechat/stickers"
    headers = {"Authorization": "Bearer " + adapter.channels["wechat"].token}
    reply = await ctx.http.post(endpoint + "/cloud", headers=headers,
                                json={"action": "download", "key": "download", "sticker_id": sid})
    assert reply.json()["state"] == "succeeded"
    assert upstream.sticker_calls[-1][1] == {"stickerId": sid}
    content = await ctx.http.get(endpoint + "/media/original/content", headers=headers)
    assert content.content == original
    path.write_bytes(original + b"changed")
    with pytest.raises(AgentError, match="已改变"):
        ctx.stickers.resolve(SendContent(type="sticker", sticker_id="face"), KEY, caps=adapter.capabilities("wechat"))


@pytest.mark.parametrize("cached_sha", [False, True])
async def test_saved_reference_survives_collection_change(ctx, wechat, cached_sha):
    adapter, upstream = wechat
    node, delivery = setup_turn(ctx)
    event, catalog, sticker = await receive(ctx, adapter, upstream)
    result = await runner(ctx, node, delivery)("save", evt_id=event.id)
    assert result["saved_id"] == sticker.md5
    assert upstream.saved == [{"id": sticker.md5, "original": None}]
    index = CloudIndex.read(catalog)
    saved, = index.references("wechat")
    assert saved.md5 == sticker.md5 and saved.kind == "saved"
    # A previous detailed read can supply SHA-256 even though list responses omit it.
    if cached_sha:
        saved.sha256 = sticker.sha256
        index.write(catalog)
    upstream.collection_version += 1
    upstream.add_event("wechat", type_="sticker-collections.changed")
    await adapter.step()
    await asyncio.gather(*adapter.cloud_workers.values())
    refreshed, = CloudIndex.read(catalog).references("wechat")
    assert refreshed.revision == upstream.revision != saved.revision
    assert (refreshed.md5, refreshed.sha256) == (sticker.md5, sticker.sha256 if cached_sha else None)
    assert not any("/stickers/saved/" in path or "/media/" in path for _, path, _ in upstream.requests)
    ctx.config.current.gate.enforce_label_levels = False
    sent = await invoke(ctx, node, delivery, "outbox.send", "fast",
        {"target": {"place": KEY}, "content": [{"type": "sticker", "sticker_id": sticker.id}]})
    assert sent["status"] == "sent"
    assert upstream.send_calls[-1]["source"] == {"kind": "saved", "stickerId": sticker.md5}


async def test_list_wechat_file_from_comms(ctx, wechat):
    _, catalog, sticker = await receive(ctx, *wechat)
    target = "wechat:peer"
    catalog.update(sticker.id, "表达期待", [target])

    async def listing(node, scope):
        delivery = new_delivery(ctx, node, lambda _: [], reply_place="comms:agent:delegate")
        result = await invoke(ctx, node, delivery, "capability.call", "list",
                              dict(capability_id="stickers.list", args=dict(kind="file", scope=scope)))
        return [item["id"] for item in result["data"]["stickers"]]

    director = ctx.nodes.director()
    assert await listing(director, target) == [sticker.id]
    assert await listing(director, "wechat:other") == []
    manager = next(node for node in ctx.store.nodes.list() if node.kind == "manager")
    ctx.config.current.routing.director_lanes = 1
    lane, = ctx.nodes.lanes()
    ctx.stickers.channel("sim_qq:peer").supports_stickers = True
    for node, scope in [(manager, target), (lane, target), (director, "sim_qq:peer")]:
        with pytest.raises(AgentError, match="目标助手渠道不支持表情"):
            await listing(node, scope)
