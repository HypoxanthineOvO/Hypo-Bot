import httpx
import pytest

from adapters.wechat.service import Directory
from adapters.wechat.source import HypoWechatSource, SourceError


@pytest.mark.parametrize("account,first,last", [
    ("wechat-local", {"nextCursor": "2"}, {"nextCursor": None}),
    ("wechat", {"hasMore": True, "nextCursor": "2"}, {"hasMore": False, "nextCursor": "2"}),
    ("wechat", {"nextCursor": "2"}, {"asOfEventCursor": "snapshot", "coverage": {}}),
])
async def test_contacts_directory_paging(account, first, last):
    cursors = []

    def respond(request):
        assert request.url.path == f"/v1/accounts/{account}/contacts"
        cursor = request.url.params.get("cursor")
        cursors.append(cursor)
        if not cursor:
            return httpx.Response(200, json={"items": [], **first})
        return httpx.Response(200, json={"items": [{"sourceId": "peer", "displayName": "联系人"}], **last})

    source = HypoWechatSource("http://mock", None, transport=httpx.MockTransport(respond))
    try:
        directory = Directory(source, "test")
        assert await directory.name(account, "peer", "peer") == "联系人"
        assert cursors == [None, "2"]
    finally:
        await source.aclose()


@pytest.mark.parametrize("body", [{}, {"items": "bad"}, {"items": [], "hasMore": True},
                                   {"items": [], "hasMore": True, "nextCursor": "same"}])
async def test_incomplete_directory_is_rejected(body):
    source = HypoWechatSource("http://mock", None, transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=body)))
    try:
        with pytest.raises(SourceError) as exc:
            async for _ in source.pages("/v1/accounts/wechat/contacts"):
                pass
        assert exc.value.code == "invalid_response"
    finally:
        await source.aclose()


@pytest.mark.parametrize("count,expected_pages", [(12461, 63), (12999, 65)])
async def test_large_contacts_directory_is_loaded_in_full(count, expected_pages):
    offsets = []

    def respond(request):
        offset = int(request.url.params.get("cursor", "0"))
        offsets.append(offset)
        assert request.url.params["limit"] == "200"
        end = min(offset + 200, count)
        items = [{"id": str(i), "displayName": f"联系人{i}"} for i in range(offset, end)]
        return httpx.Response(200, json={"items": items, "hasMore": end < count, "nextCursor": str(end)})

    source = HypoWechatSource("http://mock", None, transport=httpx.MockTransport(respond))
    try:
        directory = Directory(source, "test")
        last = str(count - 1)
        assert await directory.name("wechat-local", last, last) == f"联系人{last}"
        assert await directory.name("wechat-local", "0", "0") == "联系人0"
        assert len(directory.contacts) == count
        assert offsets == [200 * i for i in range(expected_pages)]
    finally:
        await source.aclose()


@pytest.mark.parametrize("reason", ["page_limit", "invalid_page", "non_json"])
async def test_directory_diagnostics_only_include_safe_reason(caplog, reason):
    calls = []

    def respond(request):
        calls.append(request)
        if reason == "non_json":
            return httpx.Response(200, text="private-body")
        cursor = len(calls) if reason == "page_limit" else len(calls) % 2
        return httpx.Response(200, json={"items": [{"id": "private-body"}],
                                         "nextCursor": f"private-cursor-{cursor}", "hasMore": True})

    source = HypoWechatSource("http://mock", None, transport=httpx.MockTransport(respond))
    try:
        directory = Directory(source, "test")
        assert await directory.name("private-account", "peer", "peer") is None
        assert not directory.contacts
        assert len(calls) == {"page_limit": 250, "invalid_page": 3, "non_json": 1}[reason]
        logs = [r.getMessage() for r in caplog.records if "读取微信名录失败" in r.getMessage()]
        assert len(logs) == 1 and f"reason={reason}" in logs[0] and "code=invalid_response" in logs[0]
        assert "private-" not in logs[0]
    finally:
        await source.aclose()
