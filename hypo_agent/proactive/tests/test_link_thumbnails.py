import asyncio
from io import BytesIO
from unittest.mock import AsyncMock, Mock

import httpx
from PIL import Image
import pytest

from hypo_agent.proactive import link_thumbnails as lt

PAGE = "https://news.example/story"
PIC = "https://cdn.example/pic.jpg"


@pytest.mark.parametrize("url", [
    "https://user:pw@cdn.example/x", "https://user@cdn.example/x", "http://cdn.example:443/a",
    "https://cdn.example:80/a", "https://cdn.example:99999/a", "https://cdn.example:bad/a",
    "https://xn--.example/a", "https://localhost。/x", "https://[::ffff:7f00:1]/a",
    "ftp://cdn.example/a", "http://localhost./x", "http://[::1]/a", "http://[2002::1]/a",
    "http://127.1/a", "http://0x7f000001/a", "http://2130706433/a", "http://10.1.1.1/a",
    "http://192.88.99.1/a", "http://192.0.4.1/a", "http://169.254.169.254/meta",
    "http://224.0.0.1/x", "http://[::ffff:127.0.0.1]/a", "http://[",
    PIC + ".ICO", PIC + ".svg?size=2", PIC + "/favicon.png", PIC + "/1x1.png",
    PIC + "?xsec_token=example", PIC + "?%74oken=example", PIC + "a" * 8192, PIC + "图" * 3000,
    PIC + "\n", None, {},
])
def test_bad_cover(url):
    assert lt.normalize_wechat_thumbnail_url(url) is None


def test_normalization():
    assert lt.normalize_wechat_thumbnail_url("//cdn.example:443/pic.jpg#top") == PIC
    assert lt.normalize_wechat_thumbnail_url("../a", base_url="http://site.example:80/b/c") == "http://site.example/a"
    assert lt.normalize_wechat_thumbnail_url(PIC.ljust(8192, "a")) == PIC.ljust(8192, "a")


@pytest.mark.parametrize("key", lt._META)
def test_meta(key):
    attr = "itemprop" if key == "image" else "name" if key.startswith("twitter") else "property"
    html = f"""<meta content='../pic?a=2&amp;b=3' {attr}="{key}">"""
    assert lt.html_cover(html, PAGE) == "https://news.example/pic?a=2&b=3"


@pytest.mark.parametrize("title", ["小红书 - 你访问的页面不见了", "Page Not Found", "登录", "Sign In", "安全验证", "Just a moment"])
def test_error_pages(title):
    meta = f'<meta property="og:image" content="{PIC}">'
    assert lt.html_cover(meta + f"<title>{title}</title>", PAGE) is None
    assert lt.html_cover(meta, PAGE + "/404") is None
    assert lt.html_cover(meta, PAGE + "/login") is None


def picture(fmt="JPEG", size=120):
    buf = BytesIO()
    Image.new("RGB", (size, size)).save(buf, fmt)
    return buf.getvalue()


@pytest.fixture
async def web(monkeypatch):
    requests = []
    replies = []

    def handle(req):
        requests.append(req)
        return replies.pop(0)

    async def dns(host, port, **kwargs):
        ip = "10.1.2.3" if host == "private.example" else "8.8.8.8"
        return [(2, 1, 6, "", (ip, port))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kw: httpx.MockTransport(handle))
    return requests, replies


@pytest.mark.parametrize(("mime", "body", "valid"), [
    ("image/jpeg", picture(), True), ("image/png", picture("PNG"), True),
    ("image/png", picture("PNG", 1), False), ("image/png", b"broken", False),
    ("text/html", picture(), False), ("image/svg+xml", b"<svg/>", False),
    ("image/jpeg", picture() + bytes(5 * 1024**2), False),
], ids=["jpg", "png", "pixel", "broken", "html", "svg", "oversize"])
async def test_redirected_page_and_image(web, mime, body, valid):
    requests, replies = web
    replies.extend([
        httpx.Response(302, headers={"location": "https://other.example/articles/a", "set-cookie": "a=b"}),
        httpx.Response(200, html='<meta name="twitter:image" content="/wrong">'
                                '<meta content="cover" property="og:image:secure_url">'),
        httpx.Response(301, headers={"location": PIC}),
        httpx.Response(200, content=body, headers={"content-type": mime}),
    ])
    assert await lt.resolve_thumbnail(PAGE) == (PIC if valid else None)
    assert len(requests) == 4
    for req in requests[:2]:
        assert req.headers["user-agent"].startswith("Mozilla/5.0")
        assert req.headers["accept"] == "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8"
    assert requests[2].url.path == "/articles/cover"
    for req in requests:
        assert "referer" not in req.headers and "cookie" not in req.headers
        assert req.url.host == "8.8.8.8"
        assert req.extensions["sni_hostname"] == req.headers["host"]


@pytest.mark.parametrize("image", [True, False])
@pytest.mark.parametrize("host", ["private.example", "127.0.0.1"])
async def test_private_redirect(web, image, host):
    requests, replies = web
    if image:
        replies.append(httpx.Response(200, html=f'<meta property="og:image" content="{PIC}">'))
    replies.append(httpx.Response(302, headers={"location": f"http://{host}/unsafe"}))
    assert await lt.resolve_thumbnail(PAGE) is None
    assert len(requests) == 1 + image


@pytest.mark.parametrize("key", ["BV1xyz", "av234"])
async def test_bili(web, key, monkeypatch, tmp_path):
    requests, replies = web
    monkeypatch.setattr(lt, "_BILI_PYTHON", tmp_path / "python")
    lt._BILI_PYTHON.touch()
    proc = Mock(returncode=0, communicate=AsyncMock(return_value=(b"http://i1.hdslb.com/a.jpg\n", None)))
    spawn = AsyncMock(return_value=proc)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    replies.append(httpx.Response(200, content=picture(), headers={"content-type": "image/jpeg"}))
    assert await lt.resolve_thumbnail(f"https://www.bilibili.com/video/{key}/?p=2") == "https://i1.hdslb.com/a.jpg"
    assert spawn.await_args.args[-1] == key
    assert "get_credential" not in lt._BILI_SCRIPT
    assert "credential=None" in lt._BILI_SCRIPT
    assert len(requests) == 1 and "referer" not in requests[0].headers
    assert requests[0].headers["host"] == "i1.hdslb.com"


async def test_negative_cache_and_batch_limit(monkeypatch):
    lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(lt, "resolve_thumbnail", lookup)
    batch = lt.ThumbnailBatch()
    for url in [PAGE, PAGE, *(PAGE + str(i) for i in range(10))]:
        assert await batch.lookup(url) is None
    assert lookup.await_count == 5
    assert lookup.await_args_list[1].args == (PAGE + "0",)


async def test_page_limits_and_errors(web):
    requests, replies = web
    meta = f'<meta property="og:image" content="{PIC}">'
    for resp in (
        httpx.Response(404, html=meta),
        httpx.Response(200, html=" " * (256 * 1024) + meta),
        httpx.Response(200, html=meta + "<title>小红书 - 你访问的页面不见了</title>"),
    ):
        replies.append(resp)
        assert await lt.resolve_thumbnail(PAGE) is None
    assert len(requests) == 3
    replies.extend(httpx.Response(302, headers={"location": PAGE}) for _ in range(7))
    assert await lt.resolve_thumbnail(PAGE) is None
    assert len(replies) == 1


async def test_batch_timeout(monkeypatch):
    async def slow(url):
        await asyncio.sleep(1)

    monkeypatch.setattr(lt, "resolve_thumbnail", slow)
    batch = lt.ThumbnailBatch()
    batch.remaining = 0.01
    assert await batch.lookup(PAGE) is None
    assert batch.remaining == 0


@pytest.mark.parametrize("char", ["\x7f", "\x1f", "\x9f", " ", "\\"])
def test_reject_unsafe_joined_cover(char):
    base = f"https://cdn.example/bad{char}dir/article"
    assert lt.normalize_wechat_thumbnail_url("pic.jpg", base_url=base) is None
