from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from pydantic import ValidationError
import pytest

from hypo_agent.ops_notify import DeliveryResult
from hypo_agent.config.loader import load
from hypo_agent.config.models import RssFeedConfig, XRadarConfig
from hypo_agent.ops_notify.deliver import OpsNotifier
from hypo_agent.proactive.llm import LlmResponse
from hypo_agent.proactive.state import State
from hypo_agent.proactive.x_radar import (
    MAX_FEED_BYTES,
    MAX_FEED_SUMMARY_CHARS,
    PAGE_STATE_JS,
    READ_POSTS,
    XRadarAuthBlockedError,
    capture_tweet_screenshot,
    collect_posts,
    collect_rss_feeds,
    is_tweet_url,
    parse_feed_xml,
    read_tab,
    run_x_radar,
)

AT = datetime(2026, 11, 24, 4, 30, tzinfo=timezone.utc)
X_HOME = "https://x.com/example"
TWEET = X_HOME + "/status/5"
FEED = "https://feeds.example.test/rss"
ARTICLE = "https://example.test/first"
RSS = f"""<rss version="2.0"><channel><title>Example Feed</title>
    <item><title>First release</title><link>{ARTICLE}</link><description>Benchmarks</description></item>
    <item><title>Second release</title><link>https://example.test/second</link></item>
    </channel></rss>"""


class CDPSocket:
    def __init__(self, *pages):
        self.pages = iter(pages)
        self.calls = []

    async def send(self, message):
        self.calls.append(json.loads(message))

    async def recv(self):
        call = self.calls[-1]
        if call["method"] in ("Network.enable", "Network.disable", "Page.navigate"):
            result = {"frameId": "frame"}
        else:
            expression = call["params"]["expression"]
            value = next(self.pages) if expression == PAGE_STATE_JS else []
            result = {"result": {"value": value}}
        return json.dumps({"id": call["id"], "result": result})


@pytest.mark.parametrize(("path", "title", "has_turnstile", "reason"), [
    ("/account/access", "Verify your account", False, "account_access"),
    ("/redirect/account/access", "Verify your account", False, "account_access"),
    ("/i/flow/login", "Log in to X", False, "login_required"),
    ("/login", "Log in to X", False, "login_required"),
    ("/example", "X | jUsT a MoMeNt...", False, "cloudflare_challenge"),
    ("/example", "X", True, "cloudflare_challenge"),
])
async def test_read_tab_raises_as_soon_as_a_block_is_visible(path, title, has_turnstile, reason):
    assert 'iframe[src*="challenges.cloudflare.com"]' in PAGE_STATE_JS
    assert "#cf-challenge-running" in PAGE_STATE_JS
    socket = CDPSocket({"url": f"https://x.com{path}?query=ignored#fragment", "title": title,
                        "hasTurnstile": has_turnstile})
    with pytest.raises(XRadarAuthBlockedError) as caught:
        await read_tab(socket, X_HOME, 10)
    assert (caught.value.reason, caught.value.url, caught.value.title) == (reason, "https://x.com" + path, title)
    assert [call["method"] for call in socket.calls] == [
        "Network.enable", "Page.navigate", "Network.disable", "Runtime.evaluate"]


async def test_read_tab_reports_a_login_redirect_during_loading(monkeypatch):
    sleep = AsyncMock()
    with monkeypatch.context() as mocks:
        mocks.setattr("hypo_agent.proactive.x_radar.asyncio.sleep", sleep)
        socket = CDPSocket({"url": X_HOME}, {"url": "https://x.com/i/flow/login"})
        with pytest.raises(XRadarAuthBlockedError, match="login_required"):
            await read_tab(socket, X_HOME, 10)
    sleep.assert_awaited_once_with(.5)
    assert [call["params"].get("expression") for call in socket.calls] == [
        None, None, None, PAGE_STATE_JS, READ_POSTS, PAGE_STATE_JS]


@pytest.mark.parametrize("close_status", [200, 500])
async def test_collect_posts_closes_tab_preserves_auth_error_and_stops_opening_tabs(close_status):
    calls = []
    socket = CDPSocket({"url": "https://x.com/account/access"})

    def respond(request):
        calls.append((request.method, request.url.path))
        if request.method == "PUT":
            return httpx.Response(200, json={"id": "owned-tab", "webSocketDebuggerUrl": "ws://cdp.example.test/tab"})
        return httpx.Response(close_status)

    @asynccontextmanager
    async def connect(_url, *, proxy):
        assert proxy is None
        yield socket

    cfg = XRadarConfig(target_urls=[X_HOME, "https://x.com/next"])
    with pytest.raises(XRadarAuthBlockedError, match="account_access"):
        await collect_posts(cfg, http_transport=httpx.MockTransport(respond), ws_connect=connect)
    assert calls == [("PUT", "/json/new"), ("GET", "/json/close/owned-tab")]


def test_source_health_debounces_across_block_reasons_and_resets_on_recovery(tmp_path):
    state = State(tmp_path / "state.db")

    def health():
        return state.read("SELECT status,changed_at,alerted_at,detail FROM x_radar_source_health WHERE source='x'")[0]

    assert not state.record_source_ok("x", at=AT)
    assert state.record_source_blocked("x", "account_access", "first", at=AT)
    assert not state.record_source_blocked("x", "account_access", "again", at=AT + timedelta(hours=1))
    assert health() == ("account_access", AT.isoformat(), AT.isoformat(), "again")
    changed = AT + timedelta(hours=2)
    assert not state.record_source_blocked("x", "login_required", "changed", at=changed)
    cutoff = AT + timedelta(hours=6)
    assert not state.record_source_blocked("x", "login_required", "same", at=cutoff - timedelta(microseconds=1))
    assert state.record_source_blocked("x", "login_required", "reminder", at=cutoff)
    assert health() == ("login_required", changed.isoformat(), cutoff.isoformat(), "reminder")
    assert state.record_source_ok("x", at=cutoff, detail="restored")
    assert not state.record_source_ok("x", at=cutoff + timedelta(minutes=1))
    assert health() == ("ok", cutoff.isoformat(), None, "ok")
    assert state.record_source_blocked("x", "account_access", "new", at=cutoff + timedelta(minutes=2))


def radar_config(tmp_path, **kwargs):
    return XRadarConfig(enabled=True, state_db_path=str(tmp_path / "state.db"), **kwargs)


async def test_alert_cooldown_recovery_and_dry_run(tmp_path, caplog, monkeypatch, ctx):
    from hypo_agent.duty import Duty

    cfg = radar_config(tmp_path, target_urls=[X_HOME], alert_topic="browser-health")
    blocked = XRadarAuthBlockedError("login_required", "https://x.com/login?query=ignored#fragment", "Sign in <X>")
    collect = AsyncMock(side_effect=[blocked, blocked, blocked, blocked, [], [], []])
    collect_rss = AsyncMock()
    notifier = OpsNotifier(config_dir=tmp_path, ledger_path=tmp_path / "notifier.db", env={})
    monkeypatch.setattr(notifier, "deliver", AsyncMock(wraps=notifier.deliver))
    telegram = AsyncMock(return_value="mock-message")
    core = AsyncMock(return_value=SimpleNamespace(alerted=True))
    monkeypatch.setattr(notifier, "_post_telegram", telegram)
    monkeypatch.setattr(notifier, "_post_core", core)
    blocked_result = {"x_auth_blocked": True, "auth_block_reason": "login_required", "skipped_no_new_posts": True}

    async def run(hours=0, *, dry_run=False):
        return await run_x_radar(cfg, {}, collect=collect, collect_rss=collect_rss, notifier=notifier,
                                 dry_run=dry_run, at=AT + timedelta(hours=hours))

    result = await run(dry_run=True)
    assert result == blocked_result
    health = {"consecutive_failures": 0}
    Duty(ctx).finish_slot("radar", health, "system", result)
    assert health["last_error"]["reason"] == "login_required"
    notifier.deliver.assert_not_awaited()
    assert not State(cfg.state_db_path).path.exists()
    assert await run() == await run(1) == await run(6) == blocked_result
    assert await run(7, dry_run=True) == {"skipped_no_new_posts": True}
    assert await run(7) == await run(8) == {"skipped_no_new_posts": True}
    attempts = [call.kwargs for call in notifier.deliver.await_args_list]
    assert [attempt["severity"] for attempt in attempts] == ["alert", "alert", "info"]
    assert [call.args[1].severity for call in core.await_args_list] == ["alert", "alert", "info"]
    assert [call.args[2].silent for call in telegram.await_args_list] == [False, False, True]
    assert all(attempt["topic"] == cfg.alert_topic for attempt in attempts)
    assert len({attempt["dedup_key"] for attempt in attempts}) == 3
    assert all(part in attempts[0]["plain_text"] for part in ("login_required", "https://x.com/login", "Sign in <X>", "重新登录"))
    assert "Sign in &lt;X&gt;" in attempts[0]["html_text"]
    assert "已恢复" in attempts[-1]["plain_text"]
    assert "query=ignored" not in repr(attempts) + caplog.text
    collect_rss.assert_not_awaited()


@pytest.mark.parametrize(("block_x", "item_url"), [(False, ARTICLE), (True, ARTICLE), (True, TWEET)])
async def test_rss_routes_with_feed_topics_deduplicates_and_skips_screenshots(tmp_path, block_x, item_url):
    group = "wechat:research"
    cfg = radar_config(tmp_path, target_urls=[X_HOME] if block_x else [], capture_screenshots=True,
                       rss_feeds=[{"url": FEED, "name": "Releases", "topics": ["chipsets"], "max_items": 1}],
                       group_routes=[{"target": group, "topics": ["chipsets"]}])
    collect = AsyncMock(side_effect=XRadarAuthBlockedError("account_access", "https://x.com/account/access", "Verify"))
    highlighted = {"title": "First release", "highlight": "Benchmarks", "url": item_url, "score": 0.9,
                   "worthy_for_group": True, "wants_screenshot": True}
    model = AsyncMock(return_value=LlmResponse(json.dumps({"highlights": [highlighted]}), "radar", "test"))
    # A failed health notification does not interrupt RSS collection or delivery.
    receipts = [RuntimeError("transport unavailable")] if block_x else []
    notifier = SimpleNamespace(deliver=AsyncMock(side_effect=[*receipts, DeliveryResult(True, True)]))
    screenshot = AsyncMock()
    sender = AsyncMock(return_value=True)
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text=RSS.replace(ARTICLE, item_url)))

    async def collect_rss(config):
        posts = await collect_rss_feeds(config, http_transport=transport)
        return posts + posts

    async def run(at):
        return await run_x_radar(cfg, {}, collect=collect, collect_rss=collect_rss, model_invoke=model,
                                 notifier=notifier, sender=sender, screenshot_fn=screenshot, at=at)

    result = await run(AT)
    assert result.get("x_auth_blocked", False) is block_x
    auth = {"x_auth_blocked": True, "auth_block_reason": "account_access"} if block_x else {}
    assert await run(AT + timedelta(minutes=1)) == {"skipped_no_new_posts": True, **auth}
    assert result["new_posts"] == 1 and result["highlights"][0]["topics"] == ["chipsets"]
    assert result["highlights"][0]["screenshot_path"] is None
    assert State(cfg.state_db_path).seen(item_url)
    assert "RSS/Atom" in model.await_args.args[2]
    items = json.loads(model.await_args.args[3])
    assert len(items) == 1 and items[0]["feed_name"] == "Releases" and items[0]["source"] == "rss"
    assert notifier.deliver.await_args.kwargs["topic"] == cfg.tg_topic
    assert sender.await_args.args[:2] == ("wechat", "research") and item_url in sender.await_args.args[2]
    model.assert_awaited_once()
    sender.assert_awaited_once()
    screenshot.assert_not_awaited()
    assert collect.await_count == (2 if block_x else 0)


async def test_mixed_sources_share_candidate_limit_with_x_first(tmp_path):
    cfg = radar_config(tmp_path, target_urls=[X_HOME], rss_feeds=[{"url": FEED}], max_posts_per_run=2)
    first = dict(url=TWEET, text="X item", author="Example", handle="example", timestamp="")
    collect = AsyncMock(return_value=[first, {**first, "url": X_HOME + "/status/6"}])
    rss = AsyncMock(return_value=parse_feed_xml(RSS))
    model = AsyncMock(return_value=LlmResponse('{"highlights":[]}', "radar", "test"))
    result = await run_x_radar(cfg, {}, dry_run=True, collect=collect, collect_rss=rss, model_invoke=model)
    assert result["new_posts"] == 2
    assert [item["url"] for item in json.loads(model.await_args.args[3])] == [TWEET, ARTICLE]


@pytest.mark.parametrize(("url", "expected"), [
    (TWEET, True), ("https://www.twitter.com/test/status/8?ref=link", True),
    ("https://x.com/i/web/status/8", True), ("https://x.com/test", False),
    ("https://x.com.test/test/status/8", False), ("https://x.com@test.example/test/status/8", False),
    ("https://[invalid/status/8", False), (ARTICLE, False),
])
def test_tweet_url_requires_tweet_host_and_path(url, expected):
    assert is_tweet_url(url) is expected


async def test_capture_screenshot_rejects_article_before_opening_a_tab(tmp_path):
    transport = httpx.MockTransport(lambda _: pytest.fail("article opened a CDP tab"))
    path = tmp_path / "new-directory" / "screenshot.png"
    assert await capture_tweet_screenshot(XRadarConfig(), ARTICLE, path, http_transport=transport) is None
    assert not path.parent.exists()


def test_rss_text_authors_dates_redaction_and_limit():
    xml = f"""<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/"><channel>
      <title>RSS News</title>
      <item><link></link></item>
      <item><link>javascript:alert(0)</link></item>
      <item><link>https://</link></item>
      <item><link>https://[invalid</link></item>
      <item><link>https://example.test:broken/story</link></item>
      <item><title> R&amp;D&nbsp; update </title><link>{ARTICLE}</link>
        <description><![CDATA[<p>Faster &amp; smaller</p><p>token='FixtureValue845673'</p>]]></description>
        <dc:creator>Ada</dc:creator><pubDate>Tue, 24 Nov 2026 00:00:00 GMT</pubDate>
      </item>
      <item><title>Long summary</title><link>https://example.test/long</link>
        <description>{'a' * (MAX_FEED_SUMMARY_CHARS + 20)}</description></item>
      <item><title>Same text</title><description>Same text</description><link>https://example.test/same</link></item>
    </channel></rss>""".replace("&nbsp;", "&amp;nbsp;")
    posts = parse_feed_xml(xml.encode(), default_topics=["hardware"], limit=3)
    assert posts[0] == {
        "url": ARTICLE, "author": "Ada", "handle": "RSS News", "text": "R&D update\n\nFaster & smaller token='[已隐藏密钥]'",
        "timestamp": "Tue, 24 Nov 2026 00:00:00 GMT", "source": "rss", "feed_name": "RSS News", "topics": ["hardware"],
    }
    assert posts[1]["text"].startswith("Long summary\n\n" + "a" * (MAX_FEED_SUMMARY_CHARS // 2))
    assert posts[1]["text"].endswith(f"[已截断，原文 {MAX_FEED_SUMMARY_CHARS + 20} 字，可用 url 查看全文]")
    assert posts[2]["text"] == "Same text"
    assert parse_feed_xml(xml, limit=1)[0]["url"] == ARTICLE
    assert len(parse_feed_xml(xml, limit=1)) == 1


@pytest.mark.parametrize("namespace", ['', ' xmlns="http://www.w3.org/2005/Atom"'])
def test_atom_prefers_alternate_falls_back_to_first_href_and_reads_nested_text(namespace):
    xml = f"""<feed{namespace}><title>Atom Releases</title><entry><title>New release</title>
      <link rel="self" href="https://example.test/metadata"/><link rel="alternate" href="{ARTICLE}"/>
      <author><name>Grace</name><email>grace@example.test</email></author><published>2026-11-23T00:00:00Z</published>
      <updated>2026-11-24T00:00:00Z</updated><content type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml">
      <p>Nested <em>summary</em></p></div></content></entry><entry><link rel="self" href="https://example.test/fallback"/>
      <updated>2026-11-24T00:00:00Z</updated></entry></feed>"""
    first, second = parse_feed_xml(xml, feed_name="Named Atom")
    assert (first["url"], first["author"], first["timestamp"], first["text"], first["feed_name"]) == (
        ARTICLE, "Grace", "2026-11-23T00:00:00Z", "New release\n\nNested summary", "Named Atom",
    )
    assert (second["url"], second["author"], second["timestamp"]) == (
        "https://example.test/fallback", "Named Atom", "2026-11-24T00:00:00Z",
    )


async def test_collect_feeds_skips_errors_and_oversized_stream_and_honors_per_feed_limits(caplog):
    consumed = []

    class Oversized(httpx.AsyncByteStream):
        async def __aiter__(self):
            for index, chunk in enumerate((b"x" * MAX_FEED_BYTES, b"x", b"unread")):
                consumed.append(index)
                yield chunk

    def respond(request):
        if request.url.path == "/404":
            return httpx.Response(404)
        if request.url.path == "/timeout":
            raise httpx.ReadTimeout("mock timeout", request=request)
        if request.url.path == "/malformed":
            return httpx.Response(200, text="<rss><broken>")
        if request.url.path == "/oversized":
            return httpx.Response(200, stream=Oversized())
        content = RSS.encode().ljust(MAX_FEED_BYTES, b" ")
        return httpx.Response(200, content=content)

    cfg = XRadarConfig(feed_proxy_url="http://unused.example.test:8080", rss_feeds=[
        {"url": f"https://feeds.example.test/{path}?ref=unlogged"} for path in ("404", "timeout", "malformed", "oversized")
    ] + [{"url": FEED, "name": "Working feed", "max_items": 1}])
    with caplog.at_level(logging.INFO):
        posts = await collect_rss_feeds(cfg, http_transport=httpx.MockTransport(respond))
    assert [item["url"] for item in posts] == [ARTICLE]
    assert posts[0]["feed_name"] == "Working feed"
    assert consumed == [0, 1]
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 4
    assert "unlogged" not in caplog.text


def test_feed_config_defaults_and_independent_lists():
    radar = XRadarConfig()
    assert (radar.rss_feeds, radar.feed_timeout_s, radar.feed_proxy_url, radar.alert_topic) == ([], 15.0, None, "ops")
    feed = RssFeedConfig(url=f" {FEED} ")
    assert (feed.url, feed.name, feed.topics, feed.max_items) == (FEED, "", [], 15)
    feed.topics.append("chips")
    radar.rss_feeds.append(feed)
    assert XRadarConfig().rss_feeds == [] and RssFeedConfig(url=FEED).topics == []
    assert RssFeedConfig(url="http://example.test", max_items=50).max_items == 50
    assert XRadarConfig(feed_timeout_s=60.0).feed_timeout_s == 60.0


@pytest.mark.parametrize("url", ["", "   ", "ftp://example.test/rss", "javascript:example", "http://", "/rss",
                                 "https://u@example.test/feed", "https://example.test:wrong/rss"])
def test_feed_config_rejects_invalid_urls(url):
    with pytest.raises(ValidationError):
        RssFeedConfig(url=url)


@pytest.mark.parametrize(("model", "field", "value"), [
    (RssFeedConfig, "max_items", 0), (RssFeedConfig, "max_items", 51),
    (XRadarConfig, "feed_timeout_s", 0), (XRadarConfig, "feed_timeout_s", 60.1),
])
def test_feed_config_rejects_invalid_bounds(model, field, value):
    fields = {"url": FEED} if model is RssFeedConfig else {}
    with pytest.raises(ValidationError):
        model(**fields, **{field: value})


def test_rdf_rss1_parses_channel_title_and_dc_date():
    rdf = f"""<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
      xmlns="http://purl.org/rss/1.0/" xmlns:dc="http://purl.org/dc/elements/1.1/">
      <channel rdf:about="https://example.test/journal">
        <title>Nature Materials</title>
        <link>https://example.test/journal</link>
      </channel>
      <item rdf:about="{ARTICLE}">
        <title>Solid electrolyte interface</title>
        <link>{ARTICLE}</link>
        <description>High-rate cycling stability.</description>
        <dc:creator>Marie</dc:creator>
        <dc:date>2026-11-24T08:00:00Z</dc:date>
      </item>
    </rdf:RDF>"""
    posts = parse_feed_xml(rdf, default_topics=["材料"])
    assert posts == [{
        "url": ARTICLE,
        "author": "Marie",
        "handle": "Nature Materials",
        "text": "Solid electrolyte interface\n\nHigh-rate cycling stability.",
        "timestamp": "2026-11-24T08:00:00Z",
        "source": "rss",
        "feed_name": "Nature Materials",
        "topics": ["材料"],
    }]


async def test_collect_feeds_interleaves_round_robin_and_follows_redirects():
    rss_a = """<rss version="2.0"><channel><title>Feed A</title>
      <item><title>A1</title><link>https://example.test/a1</link></item>
      <item><title>A2</title><link>https://example.test/a2</link></item>
    </channel></rss>"""
    rss_b = """<rss version="2.0"><channel><title>Feed B</title>
      <item><title>B1</title><link>https://example.test/b1</link></item>
      <item><title>B2</title><link>https://example.test/b2</link></item>
    </channel></rss>"""

    def respond(request):
        if request.url.path == "/feed-a":
            return httpx.Response(301, headers={"Location": "https://feeds.example.test/feed-a-final"})
        if request.url.path == "/feed-a-final":
            assert "Hypo-Agent/" in request.headers.get("user-agent", "")
            return httpx.Response(200, text=rss_a)
        if request.url.path == "/feed-b":
            return httpx.Response(200, text=rss_b)
        return httpx.Response(404)

    cfg = XRadarConfig(rss_feeds=[
        {"url": "https://feeds.example.test/feed-a"},
        {"url": "https://feeds.example.test/feed-b"},
    ])
    posts = await collect_rss_feeds(cfg, http_transport=httpx.MockTransport(respond))
    assert [post["url"] for post in posts] == [
        "https://example.test/a1",
        "https://example.test/b1",
        "https://example.test/a2",
        "https://example.test/b2",
    ]


async def test_collect_rss_feeds_retries_transient_error_once(caplog):
    attempts = 0

    def respond(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("transient tls reset", request=request)
        return httpx.Response(200, text=RSS)

    cfg = XRadarConfig(rss_feeds=[{"url": FEED, "name": "Retryable Feed", "max_items": 1}])
    with caplog.at_level(logging.WARNING):
        posts = await collect_rss_feeds(cfg, http_transport=httpx.MockTransport(respond))
    assert attempts == 2
    assert [post["url"] for post in posts] == [ARTICLE]
    assert not [rec for rec in caplog.records if rec.levelno == logging.WARNING]


async def test_run_x_radar_decisions_prefilter_buckets_and_fail_open(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_RADAR_DECISIONS_KEY", "fake-decisions-key")
    tech_spam = [
        {"url": f"https://tech.example.test/spam-{i}", "author": "a", "handle": "h",
         "text": f"某交易所新上线山寨币合约交易 {i}", "timestamp": AT.isoformat(),
         "source": "rss", "feed_name": "方程式新闻", "topics": []}
        for i in range(3)
    ]
    tech_good = [
        {"url": f"https://tech.example.test/good-{i}", "author": "a", "handle": "h",
         "text": f"重要 AI Agent 开源推理框架发布 {i}", "timestamp": AT.isoformat(),
         "source": "rss", "feed_name": "量子位", "topics": ["AI"]}
        for i in range(2)
    ]
    family_good = [
        {"url": "https://family.example.test/museum", "author": "b", "handle": "文博与考古",
         "text": "殷墟博物馆纪念妇好墓发掘50周年特展开展", "timestamp": AT.isoformat(),
         "source": "rss", "feed_name": "文博与考古", "topics": ["博物馆", "考古"]},
        {"url": "https://family.example.test/go", "author": "b", "handle": "围棋动态",
         "text": "三星杯世界围棋大师赛决赛决胜局战报", "timestamp": AT.isoformat(),
         "source": "rss", "feed_name": "围棋动态", "topics": ["围棋"]},
    ]
    science_err = [
        {"url": "https://science.example.test/robot", "author": "c", "handle": "IEEE",
         "text": "Quadruped robot terrain adaptation", "timestamp": AT.isoformat(),
         "source": "rss", "feed_name": "IEEE", "topics": ["机器人"]},
    ]

    decisions_calls = []

    def decisions_handler(request):
        assert request.headers["authorization"] == "Bearer fake-decisions-key"
        body = json.loads(request.content)
        decisions_calls.append(body)
        assert body["questions"][0]["type"] == "choice" and body["questions"][0]["name"] == "keep"
        assert "instructions" in body["questions"][0]
        payload = json.loads(body["input"])
        text = payload["text"]
        if payload["bucket"] == "science":
            return httpx.Response(500)
        keep_p = 0.1 if "山寨币" in text else 0.9 if payload["bucket"] == "family" else 0.75
        return httpx.Response(200, json={
            "model": body["model"],
            "answers": [{
                "name": "keep",
                "type": "choice",
                "choice": "keep" if keep_p >= 0.5 else "drop",
                "confidence": max(keep_p, 1 - keep_p),
                "probabilities": [
                    {"value": "keep", "probability": keep_p},
                    {"value": "drop", "probability": round(1 - keep_p, 4)},
                ],
            }],
        })

    captured_posts = []

    async def fake_model(_spec, _providers, _sys, user_prompt, **_kw):
        captured_posts.extend(json.loads(user_prompt))
        return LlmResponse(json.dumps({"highlights": []}), "radar", "test")

    async def fake_collect_rss(_cfg):
        return [*tech_spam, *tech_good, *family_good, *science_err]

    cfg = radar_config(
        tmp_path,
        rss_feeds=[{"url": FEED, "name": "dummy"}],
        max_posts_per_run=5,
        decisions_prefilter=True,
        decisions_endpoint="https://decisions.example.test/v1/decisions",
        decisions_api_key_env="TEST_RADAR_DECISIONS_KEY",
        decisions_keep_threshold=0.45,
        decisions_max_per_bucket=2,
    )
    result = await run_x_radar(
        cfg,
        {},
        dry_run=True,
        collect_rss=fake_collect_rss,
        model_invoke=fake_model,
        decisions_transport=httpx.MockTransport(decisions_handler),
        at=AT,
    )
    assert len(decisions_calls) == 8
    selected_urls = {p["url"] for p in captured_posts}
    assert result["new_posts"] == 5
    assert not any("spam-" in u for u in selected_urls)
    assert {"https://family.example.test/museum", "https://family.example.test/go"} <= selected_urls
    assert "https://science.example.test/robot" in selected_urls  # fail-open on HTTP 500


@pytest.mark.parametrize(("failure", "code", "http_status"), [
    (401, "auth_failed", 401), (httpx.ReadTimeout, "model_timeout", None),
    (httpx.ConnectError, "network_error", None),
])
async def test_model_failure_detail_keeps_route_without_response(failure, code, http_status):
    from hypo_agent.config.models import LlmProviderConfig
    from hypo_agent.proactive.llm import LlmError, failure_detail, invoke_model

    def handle(request):
        if isinstance(failure, int):
            return httpx.Response(failure, text="private upstream response")
        raise failure("private upstream response")

    providers = {"fixture": LlmProviderConfig(kind="openai_compat", base_url="https://fixture.invalid")}
    with pytest.raises(LlmError) as info:
        await invoke_model("fixture/test", providers, "s", "u", http_transport=httpx.MockTransport(handle))
    detail = failure_detail(info.value, "job")
    assert detail["stage"] == "model" and detail["code"] == code
    assert detail["provider"] == "fixture" and detail["model"] == "test" and detail.get("http_status") == http_status
    assert "private upstream" not in str(info.value) + repr(detail)


async def test_radar_selection_fallback_empty_batch_and_failure_alert(tmp_path, demo_config):
    from hypo_agent.proactive.llm import LlmError

    (demo_config / "proactive.yaml").write_text(
        "x_radar:\n  enabled: true\n  model: test/primary\n  fallback_model: test/fallback\n",
        encoding="utf-8",
    )
    config = load(demo_config).proactive.x_radar
    config.state_db_path = str(tmp_path / "state.db")
    collect = AsyncMock(return_value=[{
        "url": "https://x.com/example/status/123", "text": "Fixture story", "timestamp": AT.isoformat(),
        "author": "Fixture", "handle": "example",
    }])
    model = AsyncMock(side_effect=LlmError("fixture_failure"))
    notifier = SimpleNamespace(deliver=AsyncMock(return_value=DeliveryResult(True, True)))
    for hour in range(3):
        with pytest.raises(LlmError, match="fixture_failure"):
            await run_x_radar(config, {}, collect=collect, model_invoke=model, notifier=notifier,
                              at=AT + timedelta(hours=hour))
    assert [call.args[0] for call in model.await_args_list] == ["test/primary", "test/fallback"] * 3
    notifier.deliver.assert_awaited_once()
    assert notifier.deliver.await_args.kwargs["severity"] == "alert"

    model.side_effect = [LlmError("fixture_failure"), LlmResponse('{"highlights": []}', "fallback", "test")]
    notifier.deliver.reset_mock()
    result = await run_x_radar(config, {}, collect=collect, model_invoke=model, notifier=notifier,
                               at=AT + timedelta(hours=3))
    assert result["new_posts"] == 1 and not result["highlights"]
    notifier.deliver.assert_not_awaited()
    state = State(config.state_db_path)
    assert state.pending_radar() == [] and state.seen("https://x.com/example/status/123")
    assert state.record_radar_selection_failure() == 1


async def test_browser_refused_still_selects_rss_and_records_duty_error(ctx, tmp_path, caplog):
    from functools import partial
    from hypo_agent.duty import Duty

    cfg = radar_config(tmp_path, target_urls=[X_HOME], rss_feeds=[{"url": FEED}],
                       cdp_url="http://user:private@127.0.0.1:9225/")
    calls = []

    def respond(request):
        calls.append(request.url.host)
        if request.url.host == "127.0.0.1":
            raise httpx.ConnectError("connection refused private", request=request)
        assert str(request.url) == FEED
        return httpx.Response(200, text=RSS)

    transport = httpx.MockTransport(respond)
    model = AsyncMock(return_value=LlmResponse('{"highlights":[]}', "radar", "test"))
    result = await run_x_radar(cfg, {}, dry_run=True, collect=partial(collect_posts, http_transport=transport),
                               collect_rss=partial(collect_rss_feeds, http_transport=transport), model_invoke=model)
    assert calls == ["127.0.0.1", "feeds.example.test"]
    assert result["new_posts"] == 2 and json.loads(model.await_args.args[3])[0]["url"] == ARTICLE
    assert result["failures"] == ["browser_error"]
    duty = Duty(ctx)
    duty.finish_slot("radar", duty.start_slot("radar", "x_radar"), "system", result)
    health = ctx.gate.meta_get("duty:slot:radar")
    assert health["last_error"] == {"stage": "x_radar.browser.connect", "code": "connection_refused",
                                    "endpoint": "http://127.0.0.1:9225", "exception_type": "ConnectError"}
    assert "ConnectError" in caplog.text and "x_radar.browser.connect" in caplog.text
    assert "private" not in caplog.text + repr(health)


@pytest.mark.parametrize("stage", ["navigate", "extract", "cdp"])
async def test_browser_failure_preserves_only_safe_diagnostics(tmp_path, caplog, stage):
    socket = CDPSocket()
    replies = [{"id": 1, "result": {}}]
    if stage == "navigate":
        replies.extend([
            {"method": "Network.requestWillBeSent", "params": {"requestId": "doc", "type": "Document"}},
            {"method": "Network.responseReceivedExtraInfo",
             "params": {"requestId": "doc", "statusCode": 403, "headers": {"secret": "private"}}},
            {"id": 2, "result": {"errorText": "net::ERR_HTTP_RESPONSE_CODE_FAILURE"}},
        ])
    elif stage == "cdp":
        replies.append({"id": 2, "error": {"code": -32000, "message": "private"}})
    else:
        replies.extend([{"id": i, "result": {}} for i in (2, 3, 4)])
        replies.append({"id": 5, "result": {"exceptionDetails": {
            "exception": {"className": "TypeError", "description": "private"}}}})
    socket.recv = AsyncMock(side_effect=list(map(json.dumps, replies)))

    async def collect(_config):
        return await read_tab(socket, X_HOME, 10)

    result = await run_x_radar(radar_config(tmp_path, target_urls=[X_HOME]), {}, dry_run=True, collect=collect)
    detail = result["browser_error"]
    assert detail["stage"] == "x_radar.browser." + stage
    assert "private" not in repr(result) + caplog.text
    if stage == "navigate":
        assert detail["http_status"] == 403 and detail["reason"] == "net::ERR_HTTP_RESPONSE_CODE_FAILURE"
        cfg = radar_config(tmp_path, target_urls=[X_HOME])
        state = State(cfg.state_db_path)
        assert not state.path.exists()
        state.record_source_ok("x", at=AT)
        socket.recv = AsyncMock(side_effect=list(map(json.dumps, replies)))
        await run_x_radar(cfg, {}, collect=collect, at=AT)
        status, stored = state.read("SELECT status, detail FROM x_radar_source_health WHERE source='x'")[0]
        assert status == "http_403" and json.loads(stored) == detail
        assert "private" not in stored
        assert state.record_source_blocked("x", "login_required", "login", at=AT)
    elif stage == "cdp":
        assert detail["cdp_code"] == -32000 and detail["method"] == "Page.navigate"
    else:
        assert detail["js_error"] == "TypeError"


async def test_agent_reach_json_argv_timeout_and_missing_binary(tmp_path, caplog):
    from hypo_agent.proactive.reach_sources import collect_agent_reach

    # Replay the CLI JSON contract over actual subprocess pipes, including an option-like query fragment.
    binary = tmp_path / "agent-reach"
    binary.write_text("""#!/usr/bin/env python3
import json, sys, time
channel, action, *args = sys.argv[1:]
if channel == 'slow':
    time.sleep(5)
if channel == 'offline':
    print(json.dumps({'ok': False, 'error': 'private'}))
    sys.exit(1)
else:
    print(json.dumps({'ok': True, 'items': [{
        'title': 'model demo', 'url': 'https://www.' + channel + '.com/demo', 'author': 'creator',
        'published_at': '2026-11-24T04:00:00Z', 'text': json.dumps(args),
        'raw': {'play': 1234, 'duration': '04:10', 'bvid': 'BV123', 'liked_count': 89, 'token': 'private'}
    }]}))
""")
    binary.chmod(0o700)
    query = "AI demo ; --help"
    cfg = radar_config(tmp_path, agent_reach_bin=str(binary), feed_timeout_s=0.5, agent_reach_sources=[
        dict(channel="bilibili", query=query, limit=4), dict(channel="xiaohongshu", action="hot"),
        dict(channel="offline", action="hot"), dict(channel="slow", action="hot")])
    rows = await collect_agent_reach(cfg)
    assert [r["source"] for r in rows] == ["bilibili", "xiaohongshu"]
    assert json.loads(rows[0]["text"].splitlines()[-1]) == [query, "--limit", "4"]
    assert json.loads(rows[1]["text"].splitlines()[-1]) == ["--limit", "10"]
    assert rows[0]["engagement"]["play"] == 1234 and rows[1]["engagement"]["liked_count"] == 89
    assert "private" not in repr(rows) + caplog.text
    assert "channel=offline action=hot code=SourceUnavailable" in caplog.text and "TimeoutError" in caplog.text
    cfg.agent_reach_bin = str(tmp_path / "missing")
    assert await collect_agent_reach(cfg) == []
    assert "FileNotFoundError" in caplog.text


async def test_targeted_feed_has_independent_slots_and_hard_event_deadline(tmp_path):
    from hypo_agent.proactive.x_radar import purge_stale_shares

    family = "wechat:family"
    lab = "wechat:lab"
    cfg = radar_config(tmp_path, target_urls=[X_HOME], max_posts_per_run=15, max_highlights=15,
                       drip_delivery=True, wechat_targets=["wechat:legacy"],
                       group_routes=[dict(target=lab), dict(target=family, topics=["音乐会"])],
                       rss_feeds=[dict(url=FEED, topics=["文物展"], target_routes=[family], max_age_hours=72)])
    xml = RSS.split("<item><title>Second")[0] + "</channel></rss>"
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text=xml))

    async def rss(config):
        return await collect_rss_feeds(config, http_transport=transport)

    x = [dict(url=f"https://x.com/demo/status/{n}", text="新模型", handle="demo", author="A",
              timestamp=AT.isoformat(), engagement={"likes": "123"}) for n in range(15)]

    async def select(spec, providers, system, prompt, **kwargs):
        assert family not in prompt + system
        rows = json.loads(prompt)
        assert len(rows) == 16 and rows[0]["engagement"]["likes"] == "123"
        return LlmResponse(json.dumps({"highlights": [
            dict(url=r["url"], title=r["text"], highlight="实测", score=.75 if r["url"] == ARTICLE else .99,
                 worthy_for_group=True) for r in rows]}), "radar", "test")

    notifier = SimpleNamespace(deliver=AsyncMock(return_value=DeliveryResult(True, True)))
    result = await run_x_radar(cfg, {}, collect=AsyncMock(return_value=x), collect_rss=rss, at=AT,
                               model_invoke=select, notifier=notifier)
    assert len(result["highlights"]) == 16 and notifier.deliver.await_count == 15
    state = State(cfg.state_db_path)
    rows = state.list_radar_share_queue(status=None)
    assert [r["target"] for r in rows if r["url"] == ARTICLE] == [family]
    assert purge_stale_shares(cfg, at=AT + timedelta(hours=24)) == 30
    assert purge_stale_shares(cfg, at=AT + timedelta(hours=72)) == 1


async def test_null_vetoes_generic_route_and_copy_is_professional(tmp_path):
    from hypo_agent.proactive.x_radar import SYSTEM, SHARE_SYSTEM, Highlight, format_group_item

    assert all(word in SYSTEM for word in ("新模型发布", "额度", "降智", "融资", "诉讼", "发射卫星"))
    assert "随手转发" not in SHARE_SYSTEM and "我刷到" in SHARE_SYSTEM
    item = Highlight(url=ARTICLE, title="新模型", highlight="实测", score=.95, worthy_for_group=True,
                     group_copy={"lab": "量子位说，首字延迟降低 40%😂"})
    assert format_group_item(item, copy_key="lab") == "首字延迟降低 40%\n" + ARTICLE
    cfg = radar_config(tmp_path, share_model="test/writer", group_routes=[dict(target="wechat:lab")])
    model = AsyncMock(side_effect=[
        LlmResponse(json.dumps({"highlights": [item.model_dump()]}), "radar", "test"),
        LlmResponse(json.dumps({"copies": {ARTICLE: None}}), "writer", "test")])
    result = await run_x_radar(cfg, {}, collect=AsyncMock(return_value=parse_feed_xml(RSS)),
                               model_invoke=model, dry_run=True, at=AT)
    assert result["preview"]["groups"]["wechat:lab"] == []


@pytest.mark.parametrize("challenge", [True, False])
async def test_rendered_http_403_checks_challenge_before_browser_failure(tmp_path, challenge):
    socket = CDPSocket()
    page = {"url": X_HOME, "title": "Forbidden", "hasTurnstile": challenge}
    replies = [
        {"id": 1, "result": {}},
        {"method": "Network.requestWillBeSent", "params": {"requestId": "doc", "type": "Document"}},
        {"method": "Network.responseReceived", "params": {"requestId": "doc", "response": {"status": 403}}},
        {"method": "Network.responseReceived", "params": {"requestId": "doc", "response": {"status": "bad"}}},
        {"id": 2, "result": {"frameId": "main"}},
        {"id": 3, "result": {}},
        {"id": 4, "result": {"result": {"value": page}}},
    ]
    socket.recv = AsyncMock(side_effect=list(map(json.dumps, replies)))

    async def collect(_config):
        return await read_tab(socket, X_HOME, 10)

    cfg = radar_config(tmp_path, target_urls=[X_HOME])
    notifier = SimpleNamespace(deliver=AsyncMock(return_value=None))
    result = await run_x_radar(cfg, {}, collect=collect, notifier=notifier, at=AT)
    assert socket.calls[-1]["params"]["expression"] == PAGE_STATE_JS
    state = State(cfg.state_db_path)
    status, alerted = state.read("SELECT status, alerted_at FROM x_radar_source_health WHERE source='x'")[0]
    if challenge:
        assert result["auth_block_reason"] == status == "cloudflare_challenge"
        assert alerted == AT.isoformat()
    else:
        assert status == "http_403" and alerted is None
        assert result["browser_error"]["http_status"] == 403
    await run_x_radar(cfg, {}, collect=AsyncMock(return_value=[]), notifier=notifier, at=AT + timedelta(minutes=1))
    assert state.read("SELECT status, alerted_at FROM x_radar_source_health") == [("ok", None)]
    assert [call.kwargs["severity"] for call in notifier.deliver.await_args_list] == (
        ["alert", "info"] if challenge else [])


def test_agent_reach_hot_stats_and_published_time():
    from hypo_agent.config.proactive import AgentReachSource
    from hypo_agent.proactive.reach_sources import parse_items

    stats = dict(view=9234, danmaku=52, like=321, coin=17, favorite=101, share=6)
    video = dict(title="模型实测", url="https://www.bilibili.com/video/BV123",
                 published_at=int(AT.timestamp() * 1000), raw=dict(bvid="BV123", stats=stats, pic="//i1.hdslb.com/p.jpg"))
    source = AgentReachSource(channel="bilibili", action="hot")
    row, = parse_items({"ok": True, "items": [video]}, source)
    assert row["timestamp"] == AT.isoformat()
    assert row["engagement"] == dict(stats, bvid="BV123")
    assert row["thumbnail_url"] == "https://i1.hdslb.com/p.jpg"

    topic = dict(title="部署对比", url="https://www.v2ex.com/t/123", raw={"replies": 23})
    source = AgentReachSource(channel="v2ex", action="hot")
    rows = parse_items({"ok": True, "items": [dict(topic, published_at=t)
                                              for t in (AT.timestamp(), 10**30)]}, source)
    assert [row["timestamp"] for row in rows] == [AT.isoformat(), ""]
    assert all(row["engagement"] == {"replies": 23} for row in rows)


async def test_inactive_target_does_not_reserve_general_url(tmp_path):
    from hypo_agent.proactive.x_radar import _select_candidates, group_id

    active, disabled = "wechat:family", "wechat:old"
    cfg = radar_config(tmp_path, group_routes=[dict(target=active), dict(target=disabled, enabled=False)])
    first, second = parse_feed_xml(RSS)
    feeds = [
        dict(first, target_routes=[disabled], text="disabled"),
        first,
        dict(second, target_routes=[disabled, active]),
        dict(second, target_routes=["wechat:missing", active]),
    ]
    posts = await _select_candidates([], feeds, cfg, state=State(cfg.state_db_path), now=AT)
    assert posts[ARTICLE]["text"] == first["text"] and "target_routes" not in posts[ARTICLE]
    assert posts[second["url"]]["target_routes"] == [group_id(active)]


@pytest.mark.parametrize("body", [
    '<media:group><media:content url="/c.jpg"/></media:group>',
    '<media:group><media:thumbnail url="/c.jpg"/></media:group>',
    '<media:group><media:content medium="image" url="/c.jpg"/></media:group>',
    '<link rel="enclosure" type="image/jpeg" href="/c.jpg"/>',
    '<content><![CDATA[<img src="/favicon.ico"><img src="/c.jpg">]]></content>',
])
def test_feed_cover(body):
    xml = f"""<feed xmlns:media="http://search.yahoo.com/mrss/"><entry>
    <link href="https://news.example/post"/>{body}</entry></feed>"""
    assert parse_feed_xml(xml)[0]["thumbnail_url"] == "https://news.example/c.jpg"
