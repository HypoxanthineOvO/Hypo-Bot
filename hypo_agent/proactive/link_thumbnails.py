"""Public cover URLs for group link cards. Network lookups are selection-only."""
import asyncio
from contextlib import suppress
from html.parser import HTMLParser
from io import BytesIO
from ipaddress import ip_address, ip_network
from pathlib import Path
import re
import socket
import logging
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit

import httpx
import idna
from PIL import Image

from hypo_agent.gate.secrets import redact_secrets

# Additional exclusions from agent-wechat's sticker::public_ip and cdn_dns::public_ipv4.
_EXCLUDED = tuple(map(ip_network, (
    "192.0.0.0/16", "192.2.0.0/24", "192.88.99.0/24", "2001::/23", "2001:db8::/32",
    "2002::/16", "3fff::/20",
)))
_UNICAST = ip_network("2000::/3")


def _public(ip):
    return (ip.is_global and not ip.is_multicast and not ip.is_reserved
            and (ip.version == 4 or ip in _UNICAST) and not any(ip in net for net in _EXCLUDED))


def _unsafe_url_chars(url):
    return "\\" in url or any(c.isspace() or ord(c) < 32 or 127 <= ord(c) <= 159 for c in url)


def _public_url(url, base_url=None):
    if not isinstance(url, str) or not url or len(url) > 8192 or url.startswith(("#", "?")):
        return None
    if _unsafe_url_chars(url):
        return None
    try:
        if url.startswith("//"):
            url = "https:" + url
        elif base_url and not urlsplit(url).scheme:
            url = urljoin(base_url, url)
        p = urlsplit(url)
        if (not p.hostname or p.username is not None or p.scheme not in ("http", "https")
                or p.port not in (None, 443 if p.scheme == "https" else 80)):
            return None
        host = p.hostname.rstrip(".")
        if "%" in host:
            return None
        try:
            ip = ip_address(host)
        except ValueError:
            # Rust's URL parser also accepts shortened, decimal, octal and hex IPv4.
            host = idna.encode(host, uts46=True).decode("ascii").rstrip(".")
            if (host == "localhost" or host.endswith(".localhost")
                    or re.fullmatch(r"\d+|0x[0-9a-f]*", host.split(".")[-1])):
                return None
        else:
            if not _public(ip):
                return None
            host = f"[{ip}]" if ip.version == 6 else str(ip)
        result = p._replace(netloc=host, fragment="").geturl()
        if len(result.encode()) > 8192 or _unsafe_url_chars(result) or redact_secrets(result) != result:
            return None
        for key, _ in parse_qsl(p.query, keep_blank_values=True):
            if key.lower().endswith("token") or key.lower() in {"api_key", "apikey", "secret", "password"}:
                return None
        return result
    except ValueError:
        return None


def normalize_wechat_thumbnail_url(url: str | None, *, base_url: str | None = None) -> str | None:
    result = _public_url(url, base_url)
    if result and not re.search(r"\.(?:ico|svgz?)(?:$|/)|/favicon|(?<!\d)1x1(?!\d)",
                                unquote(urlsplit(result).path), re.I):
        return result
    return None


def first_cover(records, fields, base_url):
    for record in records:
        if isinstance(record, dict):
            for key in fields:
                if cover := normalize_wechat_thumbnail_url(record.get(key), base_url=base_url):
                    return cover
    return None


_META = ("og:image:secure_url", "og:image", "twitter:image", "twitter:image:src", "image")
_BAD_TITLE = re.compile(r"404|页面不见了|not found|登录|sign in|log in|安全验证|just a moment|captcha", re.I)
_BAD_PATH = re.compile(r"/(?:404|login|error|captcha|signin)(?:[./_-]|$)", re.I)


class _Images(HTMLParser):
    def __init__(self, base):
        super().__init__()
        self.base = base
        self.meta = {}
        self.img = None
        self.title = []
        self.in_title = False

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self.in_title = True
        elif tag == "img" and not self.img:
            self.img = normalize_wechat_thumbnail_url(dict(attrs).get("src"), base_url=self.base)
        elif tag == "meta":
            fields = dict(attrs)
            key = (fields.get("property") or fields.get("name") or fields.get("itemprop") or "").lower()
            if key in _META and key not in self.meta:
                if cover := normalize_wechat_thumbnail_url(fields.get("content"), base_url=self.base):
                    self.meta[key] = cover

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.title.append(data)


def html_cover(html, base_url, *, feed=False):
    parser = _Images(base_url)
    try:
        parser.feed(html)
        parser.close()
    except (AssertionError, ValueError):
        return None
    if feed:
        return parser.img
    title = " ".join("".join(parser.title).split())
    if _BAD_PATH.search(unquote(urlsplit(base_url).path)) or _BAD_TITLE.search(title):
        return None
    return next((parser.meta[k] for k in _META if k in parser.meta), None)


_IMAGE_TYPES = {"image/jpeg": "JPEG", "image/png": "PNG", "image/gif": "GIF", "image/webp": "WEBP"}


def _valid_image(data, mime):
    try:
        with Image.open(BytesIO(data), formats=[_IMAGE_TYPES[mime]]) as image:
            if min(image.size) < 120 or image.width * image.height > Image.MAX_IMAGE_PIXELS:
                return False
            image.load()
            return True
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return False


async def _fetch(url, *, image):
    timeout, redirects, limit = (5, 3, 5 * 1024**2) if image else (6, 5, 256 * 1024)
    normalize = normalize_wechat_thumbnail_url if image else _public_url
    url = normalize(url)
    async with asyncio.timeout(timeout):
        for _ in range(redirects + 1):
            if not url:
                return None
            target = httpx.URL(url)
            host = target.raw_host.decode("ascii")
            addresses = await asyncio.get_running_loop().getaddrinfo(
                host, target.port or (443 if target.scheme == "https" else 80), type=socket.SOCK_STREAM)
            ips = [ip_address(entry[4][0]) for entry in addresses]
            if not ips or not all(map(_public, ips)):
                return None
            # Pin the validated address. Keep the original Host and TLS identity.
            # A fresh transport per hop prevents cookie and connection reuse across hosts.
            ip = min(ips, key=lambda ip: ip.version)
            headers = {"Host": target.netloc, "Accept-Encoding": "identity"}
            if not image:
                headers["User-Agent"] = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                                         "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
                headers["Accept"] = "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8"
            req = httpx.Request("GET", target.copy_with(host=str(ip)),
                                headers=headers,
                                extensions={"sni_hostname": host})
            async with httpx.AsyncHTTPTransport(trust_env=False) as transport:
                response = await transport.handle_async_request(req)
                try:
                    if response.status_code in (301, 302, 303, 307, 308) and response.headers.get("location"):
                        url = normalize(response.headers["location"], base_url=url)
                        continue
                    mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                    if not response.is_success or response.headers.get("content-encoding", "identity").lower() != "identity":
                        return None
                    if image:
                        if response.status_code != 200 or mime not in _IMAGE_TYPES:
                            return None
                    elif mime not in ("text/html", "application/xhtml+xml"):
                        return None
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        remaining = limit - len(data)
                        if image and len(chunk) > remaining:
                            return None
                        data.extend(chunk[:remaining])
                        if not image and len(data) == limit:
                            break
                    if image:
                        return url if await asyncio.to_thread(_valid_image, data, mime) else None
                    return html_cover(data.decode(response.encoding or "utf-8", "replace"), url)
                finally:
                    await response.aclose()


_BILI_PYTHON = Path.home() / ".agent-reach/tools/bili-cli/venv/bin/python"
_BILI_SCRIPT = """
import asyncio, sys
from bilibili_api.video import Video
key = sys.argv[1]
args = {"aid": int(key[2:])} if key.startswith("av") else {"bvid": key}
info = asyncio.run(Video(credential=None, **args).get_info())
print(info.get("pic") or "")
"""


async def _bili_cover(key):
    if not _BILI_PYTHON.is_file():
        return None
    async with asyncio.timeout(8):
        proc = await asyncio.create_subprocess_exec(
            str(_BILI_PYTHON), "-c", _BILI_SCRIPT, key, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            stdout, _ = await proc.communicate()
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
        if not proc.returncode:
            pic = normalize_wechat_thumbnail_url(stdout.decode().strip())
            if pic:
                return normalize_wechat_thumbnail_url(urlsplit(pic)._replace(scheme="https").geturl())


async def resolve_thumbnail(url):
    try:
        if not (url := _public_url(url)):
            return None
        page = urlsplit(url)
        video = re.fullmatch(r"/video/(BV[0-9A-Za-z]+|av\d+)/?", page.path)
        if video and (page.hostname == "bilibili.com" or page.hostname.endswith(".bilibili.com")):
            cover = await _bili_cover(video[1])
        else:
            cover = await _fetch(url, image=False)
        return await _fetch(cover, image=True) if cover else None
    except (OSError, httpx.HTTPError, httpx.InvalidURL, ValueError, LookupError):
        return None
    except Exception as exc:
        # Keep the original link deliverable without logging private URLs or subprocess output.
        logging.getLogger(__name__).warning("Thumbnail lookup failed (%s)", type(exc).__name__)
        return None


class ThumbnailBatch:
    """Share positive and negative results between destinations and pending batches."""

    def __init__(self):
        self.cache = {}
        self.remaining = 15.0

    async def lookup(self, url):
        if url not in self.cache and self.remaining > 0 and len(self.cache) < 5:
            start = asyncio.get_running_loop().time()
            self.cache[url] = None
            try:
                async with asyncio.timeout(self.remaining):
                    self.cache[url] = await resolve_thumbnail(url)
            except TimeoutError:
                self.remaining = 0
                return None
            self.remaining -= asyncio.get_running_loop().time() - start
        return self.cache.get(url)
