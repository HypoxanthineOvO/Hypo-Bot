import asyncio
from ipaddress import ip_address

import httpx
import pytest

from adapters.qqbot import service


FILE_CDN = "grouptalk.c2c.qq.com"
FILE_PATH = "/asn.com/qqdownloadftnv5?sign=private-signature&sig=second%2fsignature"
PRIVATE = "private-signature"


def file_attachment(url, *, filename="报告.pdf", size=None):
    return {"url": url, "filename": filename, "content_type": "file", "size": size}


def direct_message(*attachments):
    return {"id": "file-only", "author": {"user_openid": "user-a"}, "content": "",
            "attachments": list(attachments)}


def failure_fields(record):
    fields = record.getMessage().split()
    assert fields[0] == "qq_attachment_download_failed"
    return dict(field.split("=", 1) for field in fields[1:])


@pytest.mark.parametrize("event_type,prefix,filename,mime", [
    ("C2C_MESSAGE_CREATE", "https://", "笔记.md", "text/markdown"),
    ("GROUP_AT_MESSAGE_CREATE", "//", "报告.pdf", "application/pdf"),
    ("GROUP_MESSAGE_CREATE", "", "报告.pdf", "application/pdf"),
])
async def test_file_only_message_downloads_and_pushes_bytes(application, group_message,
                                                            event_type, prefix, filename, mime):
    content = b"file bytes"

    def handler(request):
        assert request.method == "GET" and request.url.scheme == "https"
        assert request.url.host == "1.1.1.1" and request.url.raw_path.decode() == FILE_PATH
        assert request.headers["host"] == request.extensions["sni_hostname"] == FILE_CDN
        assert "authorization" not in request.headers
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(200, content=content)

    attachment = file_attachment(prefix + FILE_CDN + FILE_PATH, filename=filename, size=len(content))
    payload = direct_message(attachment)
    if event_type != "C2C_MESSAGE_CREATE":
        payload = {**group_message, "content": "", "attachments": [attachment]}
    async with application(handler) as (_, adapter, delivered):
        await adapter.dispatch(event_type, payload)
        await adapter.push_pending()
        event, = delivered
        part, = event.content
        assert (part.type, part.name, part.mime, part.size) == ("file", filename, mime, len(content))
        assert part.path.startswith("qq/") and (adapter.root / part.path).read_bytes() == content
        assert PRIVATE not in event.model_dump_json()


@pytest.mark.parametrize("url,host,reason,size", [
    (None, "-", "missing_url", None),
    ("https://grouptalk.c2c.qq.com.example/" + PRIVATE, "grouptalk.c2c.qq.com.example", "host_not_allowed", None),
    ("https://other.qq.com/" + PRIVATE, "other.qq.com", "host_not_allowed", None),
    ("http://" + FILE_CDN + FILE_PATH, FILE_CDN, "unsupported_scheme", None),
    ("https://" + PRIVATE + "@" + FILE_CDN + FILE_PATH, FILE_CDN, "invalid_authority", None),
    ("https://@" + FILE_CDN + FILE_PATH, FILE_CDN, "invalid_authority", None),
    ("https://" + FILE_CDN + ":444" + FILE_PATH, FILE_CDN, "invalid_authority", None),
    ("https://" + FILE_CDN + ":bad" + FILE_PATH, "-", "invalid_url", None),
    ("https://" + FILE_CDN + FILE_PATH, FILE_CDN, "too_large", service.INBOUND_MEDIA_BYTES + 1),
])
async def test_rejected_file_keeps_metadata_without_http(application, caplog, url, host, reason, size):
    async with application() as (_, adapter, delivered):
        await adapter.dispatch("C2C_MESSAGE_CREATE", direct_message(file_attachment(url, size=size)))
        await adapter.push_pending()
        event, = delivered
        part, = event.content
        assert part.type == "text" and "报告.pdf" in part.text and not part.path
    record, = caplog.records
    assert failure_fields(record) == {"reason": reason, "host": host, "status": "-"}
    assert PRIVATE not in caplog.text and "报告.pdf" not in caplog.text


@pytest.mark.parametrize("response,reason,status", [
    (lambda: httpx.Response(403, content=b"private response"), "http_status", "403"),
    (lambda: httpx.Response(200, headers={"Content-Length": str(service.INBOUND_MEDIA_BYTES + 1)}),
     "too_large", "200"),
])
async def test_cdn_failures_are_logged_without_credentials(application, caplog, response, reason, status):
    def handler(request):
        assert request.headers["host"] == FILE_CDN
        return response()

    async with application(handler) as (_, adapter, delivered):
        await adapter.dispatch("C2C_MESSAGE_CREATE", direct_message(file_attachment("https://" + FILE_CDN + FILE_PATH)))
        await adapter.push_pending()
        part, = delivered[0].content
        assert part.type == "text" and not part.path
    record, = caplog.records
    assert failure_fields(record) == {"reason": reason, "host": FILE_CDN, "status": status}
    assert PRIVATE not in caplog.text and "private response" not in caplog.text


@pytest.mark.parametrize("location,address,reason", [
    ("https://cdn.ftn.qq.com/file", "1.1.1.1", None),
    ("/updated-signature", "1.1.1.1", None),
    ("https://cdn.qpic.cn/file", "127.0.0.1", "address_not_public"),
    ("https://cdn.qpic.cn/file", "192.168.1.2", "address_not_public"),
    ("https://cdn.qpic.cn/file", "::1", "address_not_public"),
    ("https://cdn.qpic.cn.evil.invalid/file", "1.1.1.1", "host_not_allowed"),
    ("https://@" + FILE_CDN + "/file", "1.1.1.1", "invalid_authority"),
])
async def test_cdn_redirect_revalidates_and_pins_each_hop(application, monkeypatch, caplog, location, address, reason):
    requests = []
    resolutions = []

    async def resolve(host):
        resolutions.append(host)
        return [ip_address(address if len(resolutions) > 1 else "1.1.1.1")]

    monkeypatch.setattr(service, "_attachment_addresses", resolve)

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(302, headers={"Location": location})
        assert request.headers["host"] == request.extensions["sni_hostname"] == resolutions[-1]
        assert request.url.host == address
        return httpx.Response(200, content=b"redirected document")

    async with application(handler) as (_, adapter, delivered):
        await adapter.dispatch("C2C_MESSAGE_CREATE", direct_message(file_attachment("https://" + FILE_CDN + FILE_PATH)))
        await adapter.push_pending()
        part, = delivered[0].content
        if reason:
            assert len(requests) == 1 and part.type == "text"
            assert failure_fields(caplog.records[0])["reason"] == reason
        else:
            assert len(requests) == 2 and part.type == "file"
            assert (adapter.root / part.path).read_bytes() == b"redirected document"


async def test_cdn_redirect_limit_uses_existing_message_deadline(application, caplog):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(302, headers={"Location": "/cycle"})

    async with application(handler) as (_, adapter, delivered):
        await adapter.dispatch("C2C_MESSAGE_CREATE", direct_message(file_attachment("https://" + FILE_CDN + FILE_PATH)))
        await adapter.push_pending()
        assert delivered[0].content[0].type == "text"
    assert len(calls) == service.MAX_ATTACHMENT_REDIRECTS + 1
    assert failure_fields(caplog.records[0])["reason"] == "redirect_limit"


@pytest.mark.parametrize("error,reason", [(httpx.ReadTimeout, "http_timeout"), (httpx.ConnectError, "http_error")])
async def test_transport_failure_does_not_block_second_file(application, caplog, error, reason):
    def handler(request):
        if request.url.path == "/asn.com/qqdownloadftnv5":
            assert request.extensions["timeout"]["read"] == service.ATTACHMENT_HTTP_TIMEOUT.read
            raise error(str(request.url), request=request)
        return httpx.Response(200, content=b"ok")

    async with application(handler) as (_, adapter, delivered):
        await adapter.dispatch("C2C_MESSAGE_CREATE", direct_message(
            file_attachment("https://" + FILE_CDN + FILE_PATH),
            file_attachment("https://" + FILE_CDN + "/next", filename="笔记.md"),
        ))
        await adapter.push_pending()
        first, second = delivered[0].content
        assert first.type == "text" and second.type == "file"
        assert (adapter.root / second.path).read_bytes() == b"ok"
    record, = caplog.records
    assert failure_fields(record) == {"reason": reason, "host": FILE_CDN, "status": "-"}
    assert PRIVATE not in caplog.text


async def test_stream_over_remaining_byte_budget_is_not_saved(application, monkeypatch, caplog):
    class BodyWithoutLength(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"xx"

    def handler(request):
        if request.url.path == "/first":
            return httpx.Response(200, content=b"abc")
        return httpx.Response(200, stream=BodyWithoutLength())

    monkeypatch.setattr(service, "INBOUND_MEDIA_BYTES", 4)
    async with application(handler) as (_, adapter, delivered):
        await adapter.dispatch("C2C_MESSAGE_CREATE", direct_message(
            file_attachment("https://" + FILE_CDN + "/first", filename="笔记.md"),
            file_attachment("https://" + FILE_CDN + FILE_PATH),
        ))
        await adapter.push_pending()
        first, second = delivered[0].content
        assert first.type == "file" and first.size == 3
        assert second.type == "text" and list((adapter.root / "qq").iterdir()) == [adapter.root / first.path]
    record, = caplog.records
    assert failure_fields(record) == {"reason": "too_large", "host": FILE_CDN, "status": "200"}


async def test_message_deadline_falls_back_for_remaining_files_and_delivers(application, monkeypatch, caplog):
    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"partial file"
            await asyncio.Event().wait()

    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, stream=SlowBody())

    monkeypatch.setattr(service, "ATTACHMENT_MESSAGE_TIMEOUT", 0.1)
    async with application(handler) as (_, adapter, delivered):
        await adapter.dispatch("C2C_MESSAGE_CREATE", direct_message(
            file_attachment("https://" + FILE_CDN + FILE_PATH),
            file_attachment("https://" + FILE_CDN + "/next", filename="笔记.md"),
        ))
        await adapter.push_pending()
        assert [part.type for part in delivered[0].content] == ["text", "text"]
        assert calls == ["/asn.com/qqdownloadftnv5"] and not list(adapter.root.rglob("*"))
    assert [failure_fields(record) for record in caplog.records] == [
        {"reason": "message_timeout", "host": FILE_CDN, "status": "200"},
        {"reason": "message_timeout", "host": FILE_CDN, "status": "-"},
    ]
    assert PRIVATE not in caplog.text
