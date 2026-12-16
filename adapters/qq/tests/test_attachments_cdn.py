import httpx
import pytest

from adapters.qq.attachments import fetch_attachments
from adapters.qq.source import HypoQQSource


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["reason", "detail"])
async def test_pending_cdn_attachment_is_downloaded_and_saved(tmp_path, field):
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path.endswith("/attachments"):
            return httpx.Response(200, json={"items": [{"id": "asset", "status": "pending",
                                                        field: "cdn_on_demand", "name": "file.txt"}]})
        return httpx.Response(200, content=b"downloaded", headers={"Content-Type": "text/plain"})

    source = HypoQQSource("http://127.0.0.1:1234", None, timeout=5.0,
                          transport=httpx.MockTransport(respond))
    try:
        batch = await fetch_attachments(source, tmp_path, "channel", "account", "message", 1024)
    finally:
        await source.aclose()

    assert [request.url.path for request in requests] == [
        "/v1/accounts/account/messages/message/attachments",
        "/v1/accounts/account/attachments/asset/content",
    ]
    assert requests[0].extensions["timeout"]["read"] == 5.0
    assert requests[1].extensions["timeout"]["read"] == 20.0
    assert batch.items[0].status == "available"
    assert (tmp_path / batch.items[0].content.path).read_bytes() == b"downloaded"


@pytest.mark.asyncio
async def test_ordinary_pending_attachment_does_not_download(tmp_path):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"items": [{"id": "asset", "status": "pending",
                                                    "reason": "waiting"}]})

    source = HypoQQSource("http://127.0.0.1:1234", None, transport=httpx.MockTransport(respond))
    try:
        batch = await fetch_attachments(source, tmp_path, "channel", "account", "message", 1024)
    finally:
        await source.aclose()

    assert len(requests) == 1
    assert requests[0].url.path.endswith("/messages/message/attachments")
    assert batch.items[0].status == "pending"
    assert batch.items[0].content is None
