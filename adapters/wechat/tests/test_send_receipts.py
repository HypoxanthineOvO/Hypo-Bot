import pytest

from .conftest import client
from .test_assistant_send import make_send_app


@pytest.mark.parametrize("kind, task", [
    ("sticker", {"messageId": "msg", "serverMessageId": "srv", "adapterReceipt": {
        "result": {"messageId": "nested", "serverMessageId": "nested-srv"}}}),
    ("sticker", {"adapterReceipt": {"id": "legacy", "serverId": "legacy-srv",
                                    "result": {"messageId": "msg", "serverMessageId": "srv"}}}),
    ("text", {"adapterReceipt": {"id": "msg", "serverId": "srv"}}),
    ("image", {"adapterReceipt": {"messageId": "msg", "serverMessageId": "srv"}}),
    ("file", {"adapterReceipt": {"sendId": "msg", "result": {"nativeReceipt": {"serverMessageId": "srv"}}}}),
])
async def test_send_receipt_ids(tmp_path, fake, kind, task):
    app, _ = make_send_app(tmp_path, fake.url)
    adapter = app.state.adapter
    key = "wechat:snd_receipt"
    if kind == "sticker":
        key += ":sticker:0"
        part = {"type": "sticker", "source": {"kind": "saved", "stickerId": "example"}}
    elif kind == "text":
        part = {"type": "text", "text": "hello"}
    else:
        key += ":file:0"
        adapter.bindings["wechat"][0].allow_send_files = True
        (tmp_path / "files").mkdir(exist_ok=True)
        path = tmp_path / "files" / ("shot.png" if kind == "image" else "note.txt")
        path.write_bytes(b"sample")
        part = {"type": "file", "file_id": "fil_q", "path": path.name, "name": path.name,
                "mime": "image/png" if kind == "image" else "text/plain", "size": path.stat().st_size}
    fake.state.send_sequences[key] = ["queued", {"state": "sent", **task}]
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        response = await api.post("/wechat/v1/send", json={
            "snd_id": "snd_receipt", "place_id": "filehelper", "content": [part]})
        assert response.status_code == 200, response.text
        assert response.json()["channel_message_id"] == "msg"
        _, (saved,) = adapter._load_send_plan("wechat", "snd_receipt")
        assert saved["server_id"] == "srv"
