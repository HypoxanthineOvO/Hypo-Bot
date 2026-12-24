from datetime import datetime, timedelta, timezone
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
from pydantic import ValidationError
import pytest

from hypo_agent.ops_notify import DeliveryResult
from hypo_agent.config.models import RssFeedConfig, XRadarConfig, XRadarGroupRoute
from hypo_agent.proactive.llm import LlmResponse
from hypo_agent.proactive.state import State, canonical_url
from hypo_agent.proactive.x_radar import (
    SHARE_SYSTEM,
    _draft_group_shares,
    _is_post_too_old,
    _is_similar_radar_story,
    _parse_post_timestamp,
    _recent_group_chat_messages,
    _select_candidates,
    collect_rss_feeds,
    dedup_prompt,
    deliver_selection,
    drain_x_radar_queue,
    parse_feed_xml,
    run_x_radar,
)

AT = datetime(2026, 11, 25, 16, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
AT_UTC = AT.astimezone(timezone.utc)
WX_GROUP = "wechat:fixture-lab@chatroom"
QQ_GROUP = "qq:fixture-qq-room"
QQ_OWNER_PLACE = "qq_owner:group:fixture-team"


def test_config_models_bounds_and_defaults():
    cfg = XRadarConfig()
    assert cfg.max_post_age_hours is None
    assert cfg.dedup_lookback_hours == 120.0
    assert cfg.group_chat_lookback_hours == 48.0

    route = XRadarGroupRoute(target=WX_GROUP, tone_hint="a" * 500, dedup_lookback_hours=720.0)
    assert len(route.tone_hint) == 500
    assert route.dedup_lookback_hours == 720.0
    assert route.chat_place_keys == []

    assert RssFeedConfig(url="https://example.test/rss", max_age_hours=2160.0).max_age_hours == 2160.0
    assert XRadarConfig(max_post_age_hours=2160.0, dedup_lookback_hours=2160.0, group_chat_lookback_hours=0.0)

    with pytest.raises(ValidationError):
        XRadarGroupRoute(target=WX_GROUP, tone_hint="a" * 501)
    with pytest.raises(ValidationError):
        XRadarGroupRoute(target=WX_GROUP, dedup_lookback_hours=0)
    with pytest.raises(ValidationError):
        RssFeedConfig(url="https://example.test/rss", max_age_hours=2161)
    with pytest.raises(ValidationError):
        XRadarConfig(max_post_age_hours=2161)
    with pytest.raises(ValidationError):
        XRadarConfig(dedup_lookback_hours=2161)
    with pytest.raises(ValidationError):
        XRadarConfig(group_chat_lookback_hours=169)


def test_canonical_url_and_state_seen_stage_radar(tmp_path):
    assert canonical_url(" https://www.twitter.com/OpenAI/status/12345/?s=20&t=abc&utm_source=x#top ") == (
        "https://x.com/OpenAI/status/12345"
    )
    assert canonical_url("https://mobile.x.com/user/status/99?t=1&foo=2") == (
        "https://x.com/user/status/99?foo=2"
    )
    assert canonical_url("https://example.test:443/news/item/?b=2&utm_medium=rss&oc=5&a=1") == (
        "https://example.test/news/item?a=1&b=2"
    )
    assert canonical_url("http://example.test:80/post/?s=keep&ref=home") == (
        "http://example.test/post?s=keep"
    )

    state = State(tmp_path / "state.db")
    raw_url = "https://twitter.com/alice/status/100/?s=20&utm_campaign=share"
    state.stage_radar("batch-1", [raw_url], {"highlights": []}, AT_UTC)

    assert state.seen(raw_url)
    assert state.seen("https://x.com/alice/status/100")
    assert state.seen("https://mobile.x.com/alice/status/100/?t=xyz")
    assert not state.seen("https://x.com/alice/status/101")


@pytest.mark.asyncio
async def test_select_candidates_and_deliver_selection_dedup_canonical_variants(tmp_path):
    cfg = XRadarConfig(
        enabled=True,
        state_db_path=str(tmp_path / "state.db"),
        drip_delivery=True,
    )
    state = State(cfg.state_db_path)

    x_posts = [
        {"url": "https://x.com/user/status/1?s=20", "author": "A", "handle": "a", "text": "post 1", "timestamp": ""},
        {"url": "https://twitter.com/user/status/1/?t=99", "author": "A", "handle": "a", "text": "post 1 dup", "timestamp": ""},
    ]
    rss_posts = [
        {"url": "https://example.test/article/?b=2&a=1&utm_source=feed", "author": "B", "handle": "b",
         "text": "art", "timestamp": "", "source": "rss", "feed_name": "F", "topics": []},
        {"url": "https://example.test/article?a=1&b=2&oc=1", "author": "B", "handle": "b",
         "text": "art dup", "timestamp": "", "source": "rss", "feed_name": "F", "topics": []},
    ]
    selected = await _select_candidates(x_posts, rss_posts, cfg, state=state, now=AT_UTC)
    assert list(selected) == [
        "https://x.com/user/status/1?s=20",
        "https://example.test/article/?b=2&a=1&utm_source=feed",
    ]

    # Drip queue dedups pending URLs by canonical_url so tracking/slash variants don't double-enqueue
    route_cfg = XRadarConfig(
        enabled=True,
        state_db_path=str(tmp_path / "drip_state.db"),
        drip_delivery=True,
        group_routes=[{"target": WX_GROUP, "topics": ["AI"]}],
    )
    drip_state = State(route_cfg.state_db_path)
    notifier = SimpleNamespace(deliver=AsyncMock(return_value=DeliveryResult(True, True)), send_photos=AsyncMock())
    sender = AsyncMock(return_value=True)

    sel1 = {"highlights": [{
        "url": "https://example.test/news/42/?utm_source=x",
        "title": "News 42",
        "highlight": "Highlight 42",
        "score": 0.9,
        "worthy_for_group": True,
        "topics": ["AI"],
    }]}
    sel2 = {"highlights": [{
        "url": "https://example.test/news/42",
        "title": "News 42",
        "highlight": "Highlight 42",
        "score": 0.9,
        "worthy_for_group": True,
        "topics": ["AI"],
    }]}
    await deliver_selection("k1", sel1, route_cfg, state=drip_state, notifier=notifier, sender=sender, owner_target=None, at=AT_UTC)
    await deliver_selection("k2", sel2, route_cfg, state=drip_state, notifier=notifier, sender=sender, owner_target=None, at=AT_UTC + timedelta(minutes=5))
    pending = drip_state.list_radar_share_queue(target=WX_GROUP, status="pending")
    assert len(pending) == 1


def test_timestamp_parsing_and_freshness_helpers():
    assert _parse_post_timestamp("") is None
    assert _parse_post_timestamp("not-a-timestamp") is None
    assert _parse_post_timestamp("2026-11-25T08:00:00Z") == datetime(2026, 11, 25, 8, 0, tzinfo=timezone.utc)
    assert _parse_post_timestamp("Tue, 24 Nov 2026 12:00:00 GMT") == datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    assert _parse_post_timestamp("Tue, 24 Nov 2026 12:00:00") == datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    assert _parse_post_timestamp("2026-11-24") == datetime(2026, 11, 24, 23, 59, 59, tzinfo=timezone.utc)

    now = datetime(2026, 11, 25, 8, 0, tzinfo=timezone.utc)
    # 2026-11-24 date-only -> 2026-11-24T23:59:59Z -> ~8h old -> kept under 36h
    assert not _is_post_too_old({"timestamp": "2026-11-24"}, now=now, default_max_age_hours=36.0)
    # 2026-11-20 date-only -> 2026-11-20T23:59:59Z -> ~104h old -> dropped under 36h, kept under 720h
    assert _is_post_too_old({"timestamp": "2026-11-20"}, now=now, default_max_age_hours=36.0)
    assert not _is_post_too_old({"timestamp": "2026-11-20", "max_age_hours": 720.0}, now=now, default_max_age_hours=36.0)
    # No timestamp or unparseable -> preserved
    assert not _is_post_too_old({"timestamp": ""}, now=now, default_max_age_hours=36.0)
    assert not _is_post_too_old({"timestamp": "bad-date"}, now=now, default_max_age_hours=36.0)
    # No max_age -> preserved
    assert not _is_post_too_old({"timestamp": "2020-01-01T00:00:00Z"}, now=now, default_max_age_hours=None)


@pytest.mark.asyncio
async def test_freshness_filtering_per_feed_max_age_and_no_prompt_leak(tmp_path):
    # Verify parse_feed_xml only adds max_age_hours when provided
    rss_xml = """<rss version="2.0"><channel><title>Feed</title>
      <item><title>Museum Show</title><link>https://example.test/museum</link>
        <pubDate>Sun, 15 Nov 2026 08:00:00 GMT</pubDate></item>
    </channel></rss>"""
    assert "max_age_hours" not in parse_feed_xml(rss_xml)[0]
    assert parse_feed_xml(rss_xml, max_age_hours=720.0)[0]["max_age_hours"] == 720.0

    tech_xml = """<rss version="2.0"><channel><title>Tech</title>
      <item><title>Stale Tech</title><link>https://example.test/tech-old</link>
        <pubDate>Mon, 23 Nov 2026 07:00:00 GMT</pubDate></item>
      <item><title>Fresh Tech</title><link>https://example.test/tech-new</link>
        <pubDate>Wed, 25 Nov 2026 06:00:00 GMT</pubDate></item>
      <item><title>Undated Tech</title><link>https://example.test/tech-undated</link></item>
    </channel></rss>"""

    def handler(request):
        if "museum" in str(request.url):
            return httpx.Response(200, text=rss_xml)
        return httpx.Response(200, text=tech_xml)

    cfg = XRadarConfig(
        enabled=True,
        model="test/radar",
        state_db_path=str(tmp_path / "state.db"),
        target_urls=["https://x.com/home"],
        max_post_age_hours=36.0,
        rss_feeds=[
            {"url": "https://feeds.example.test/museum", "name": "文博与考古", "topics": ["博物馆"], "max_age_hours": 720.0},
            {"url": "https://feeds.example.test/tech", "name": "Tech", "topics": ["AI"]},
        ],
    )
    rss_posts = await collect_rss_feeds(cfg, http_transport=httpx.MockTransport(handler))
    captured_user_posts = []

    async def fake_model(_spec, _providers, _sys, user_prompt, **_kw):
        captured_user_posts.extend(json.loads(user_prompt))
        return LlmResponse(json.dumps({"highlights": []}), "radar", "test")

    result = await run_x_radar(
        cfg, {}, dry_run=True,
        collect=AsyncMock(return_value=[
            {"url": "https://x.com/a/status/1", "author": "A", "handle": "a", "text": "Old X",
             "timestamp": "2026-11-22T00:00:00Z"},
            {"url": "https://x.com/a/status/2", "author": "A", "handle": "a", "text": "Fresh X",
             "timestamp": "2026-11-25T05:00:00Z"},
        ]),
        collect_rss=AsyncMock(return_value=rss_posts),
        model_invoke=fake_model,
        at=AT_UTC,
    )

    urls = [item["url"] for item in captured_user_posts]
    assert result["new_posts"] == len(urls)
    assert "https://x.com/a/status/2" in urls
    assert "https://x.com/a/status/1" not in urls
    assert "https://example.test/museum" in urls  # ~240h old, kept by per-feed 720h
    assert "https://example.test/tech-new" in urls
    assert "https://example.test/tech-undated" in urls
    assert "https://example.test/tech-old" not in urls  # ~49h old > 36h
    assert all("max_age_hours" not in post for post in captured_user_posts)


@pytest.mark.asyncio
async def test_stage1_semantic_dedup_context_in_system_prompt_keeps_user_prompt_list(tmp_path):
    assert dedup_prompt([]) == ""
    many = [{"title": f"T{i}", "summary": f"S{i}"} for i in range(80)]
    rendered = dedup_prompt(many)
    assert "recent_collected" in rendered
    assert "T0" in rendered and "T79" in rendered and "已截断" not in rendered
    huge = [{"title": f"H{i}", "summary": "摘要" * 2000} for i in range(10)]
    clipped = dedup_prompt(huge)
    assert "H0" in clipped and "H9" not in clipped

    cfg = XRadarConfig(
        enabled=True,
        model="test/radar",
        state_db_path=str(tmp_path / "state.db"),
        dedup_lookback_hours=120.0,
    )
    state = State(cfg.state_db_path)
    state.save_materials([
        {
            "id": "mat_recent",
            "url": "https://example.test/recent",
            "title": "近期已收录事件",
            "content": "最近三天内收集过的详细报道。",
            "raw_excerpt": "",
            "source_kind": "rss",
            "source_name": "F",
            "author": "A",
            "published_at": "",
            "collected_at": (AT_UTC - timedelta(hours=24)).isoformat(),
            "screenshot_path": None,
            "topics": ["AI"],
            "score": 0.9,
            "worthy_for_group": True,
        },
        {
            "id": "mat_old",
            "url": "https://example.test/old",
            "title": "超时旧素材",
            "content": "十天前的旧素材。",
            "raw_excerpt": "",
            "source_kind": "rss",
            "source_name": "F",
            "author": "A",
            "published_at": "",
            "collected_at": (AT_UTC - timedelta(hours=200)).isoformat(),
            "screenshot_path": None,
            "topics": ["AI"],
            "score": 0.9,
            "worthy_for_group": True,
        },
    ])

    captured = {}

    async def fake_model(_spec, _providers, sys_prompt, user_prompt, **_kw):
        captured["sys"] = sys_prompt
        captured["user"] = json.loads(user_prompt)
        return LlmResponse(json.dumps({"highlights": []}), "radar", "test")

    await run_x_radar(
        cfg, {}, dry_run=True,
        collect=AsyncMock(return_value=[{
            "url": "https://x.com/a/status/55",
            "author": "A",
            "handle": "a",
            "text": "Fresh candidate",
            "timestamp": AT_UTC.isoformat(),
        }]),
        model_invoke=fake_model,
        at=AT_UTC,
    )

    assert isinstance(captured["user"], list)
    assert len(captured["user"]) == 1
    assert "recent_collected" in captured["sys"]
    assert "近期已收录事件" in captured["sys"]
    assert "超时旧素材" not in captured["sys"]


def _init_core_db(path):
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE events (id TEXT PRIMARY KEY, data TEXT NOT NULL)")


def _insert_event(db, event_id, *, channel_id, place_id, occurred_at, sender_name, text,
                  kind="message", passive_system=False, content=None, bot=False):
    payload = {
        "id": event_id,
        "kind": kind,
        "occurred_at": occurred_at,
        "channel_id": channel_id,
        "place": {"id": place_id, "kind": "group"},
        "sender": {"account": "u1", "display_name": sender_name},
        "passive_system": passive_system,
        "seen_from": "assistant",
        "from_self": bot,
        "content": content if content is not None else [{"type": "text", "text": text}],
    }
    db.execute("INSERT INTO events VALUES (?, ?)", (event_id, json.dumps(payload, ensure_ascii=False)))


def test_recent_group_chat_messages_filters_pairs_placeholders_and_fails_open(tmp_path):
    assert _recent_group_chat_messages(None, WX_GROUP, since=AT_UTC - timedelta(hours=48)) == []
    assert _recent_group_chat_messages(tmp_path / "missing.db", WX_GROUP, since=AT_UTC - timedelta(hours=48)) == []

    no_events_db = tmp_path / "no_events.db"
    with sqlite3.connect(no_events_db) as db:
        db.execute("CREATE TABLE places (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
    assert _recent_group_chat_messages(no_events_db, WX_GROUP, since=AT_UTC - timedelta(hours=48)) == []

    core_db_path = tmp_path / "core.db"
    _init_core_db(core_db_path)
    with sqlite3.connect(core_db_path) as db:
        # Paired wechat + wechat_owner duplicate (who, text)
        _insert_event(db, "e1", channel_id="wechat", place_id="fixture-lab@chatroom",
                      occurred_at=(AT_UTC - timedelta(hours=3)).isoformat(),
                      sender_name="张三", text="刚才发过 ISSCC 论文新闻了")
        _insert_event(db, "e2", channel_id="wechat_owner", place_id="fixture-lab@chatroom",
                      occurred_at=(AT_UTC - timedelta(hours=3)).isoformat(),
                      sender_name="张三", text="刚才发过 ISSCC 论文新闻了")
        # Pure placeholders and passive_system and stale messages should be skipped
        _insert_event(db, "e3", channel_id="wechat", place_id="fixture-lab@chatroom",
                      occurred_at=(AT_UTC - timedelta(hours=2)).isoformat(),
                      sender_name="李四", text="[表情]")
        _insert_event(db, "e4", channel_id="wechat", place_id="fixture-lab@chatroom",
                      occurred_at=(AT_UTC - timedelta(hours=2)).isoformat(),
                      sender_name="李四", text="[图片]\n[附件暂未就绪，可按消息编号补查]")
        _insert_event(db, "e5", channel_id="wechat", place_id="fixture-lab@chatroom",
                      occurred_at=(AT_UTC - timedelta(hours=2)).isoformat(),
                      sender_name="系统", text="passive", passive_system=True)
        _insert_event(db, "e6", channel_id="wechat", place_id="fixture-lab@chatroom",
                      occurred_at=(AT_UTC - timedelta(hours=60)).isoformat(),
                      sender_name="王五", text="太久之前的消息")
        _insert_event(db, "e7", channel_id="wechat_owner", place_id="fixture-lab@chatroom",
                      occurred_at=(AT_UTC - timedelta(hours=1)).isoformat(),
                      sender_name="李四", text="确实，那篇封装不错",
                      content=[{"type": "text", "text": "确实，那篇封装不错"}, {"type": "image", "text": "图片.jpg"}])
        # QQ paired qq_owner:group:fixture-team
        _insert_event(db, "q1", channel_id="qq_owner", place_id="group:fixture-team",
                      occurred_at=(AT_UTC - timedelta(hours=4)).isoformat(),
                      sender_name="哲哲", text="OpenAI 今天出新模型了吗")

    wx_msgs = _recent_group_chat_messages(core_db_path, WX_GROUP, since=AT_UTC - timedelta(hours=48))
    assert len(wx_msgs) == 2
    assert [m["who"] for m in wx_msgs] == ["张三", "李四"]
    assert wx_msgs[0]["text"] == "刚才发过 ISSCC 论文新闻了"
    assert wx_msgs[1]["text"] == "确实，那篇封装不错"

    qq_msgs = _recent_group_chat_messages(
        core_db_path, QQ_GROUP, extra_place_keys=[QQ_OWNER_PLACE], since=AT_UTC - timedelta(hours=48),
    )
    assert len(qq_msgs) == 1
    assert qq_msgs[0]["who"] == "哲哲"
    assert qq_msgs[0]["text"] == "OpenAI 今天出新模型了吗"


@pytest.mark.asyncio
async def test_stage2_draft_group_shares_passes_recent_shares_and_group_chat(tmp_path):
    assert "群友会立刻想接话" in SHARE_SYSTEM
    assert "recent_group_shares" in SHARE_SYSTEM
    assert "recent_group_chat" in SHARE_SYSTEM
    assert "研究/学术方向" in SHARE_SYSTEM
    assert "include_url=true" in SHARE_SYSTEM

    core_db_path = tmp_path / "core.db"
    _init_core_db(core_db_path)
    with sqlite3.connect(core_db_path) as db:
        _insert_event(db, "wx1", channel_id="wechat_owner", place_id="fixture-lab@chatroom",
                      occurred_at=(AT_UTC - timedelta(hours=5)).isoformat(),
                      sender_name="群友A", text="群里已经讨论过华为 ISSCC 论文了")
        _insert_event(db, "qq1", channel_id="qq_owner", place_id="group:fixture-team",
                      occurred_at=(AT_UTC - timedelta(hours=2)).isoformat(),
                      sender_name="群友B", text="刚聊完这波 Agent 新工具")

    state = State(tmp_path / "state.db")
    # Enqueue & complete one share for WX_GROUP 20 days ago (outside 120h default, inside 720h route override)
    # and one pending share 2 hours ago for QQ_GROUP
    state.enqueue_radar_shares(WX_GROUP, [{
        "id": "xsh_old_wx",
        "batch_id": "b0",
        "url": "https://example.test/museum-old",
        "text": "20天前发过的博物馆特展",
        "photos": [],
        "image_first": False,
        "is_route": True,
        "score": 0.9,
        "due_at": AT_UTC - timedelta(days=20),
        "expires_at": AT_UTC - timedelta(days=19),
        "created_at": AT_UTC - timedelta(days=20),
    }], max_pending=5, at=AT_UTC - timedelta(days=20))
    state.complete_radar_share(
        "xsh_old_wx", batch_id="b0", target=WX_GROUP, url="https://example.test/museum-old",
        at=AT_UTC - timedelta(days=20), group_day="2026-11-05", is_route=True,
    )
    state.enqueue_radar_shares(QQ_GROUP, [{
        "id": "xsh_pend_qq",
        "batch_id": "b1",
        "url": "https://example.test/qq-pending",
        "text": "待发送的 Agent 工具分享",
        "photos": [],
        "image_first": False,
        "is_route": True,
        "score": 0.9,
        "due_at": AT_UTC + timedelta(minutes=20),
        "expires_at": AT_UTC + timedelta(hours=12),
        "created_at": AT_UTC - timedelta(hours=2),
    }], max_pending=5, at=AT_UTC - timedelta(hours=2))

    cfg = XRadarConfig(
        enabled=True,
        model="stage1/selector",
        share_model="stage2/writer",
        core_db_path=core_db_path,
        state_db_path=str(tmp_path / "state.db"),
        dedup_lookback_hours=120.0,
        group_chat_lookback_hours=48.0,
        group_routes=[
            {"target": WX_GROUP, "topics": ["AI"], "dedup_lookback_hours": 720.0,
             "require_group_copy": True, "tone_hint": "实验室群"},
            {"target": QQ_GROUP, "topics": ["AI"], "include_url": False,
             "chat_place_keys": [QQ_OWNER_PLACE], "require_group_copy": True, "tone_hint": "老同学群"},
        ],
    )

    stage2_payloads = {}

    async def fake_model(spec, _providers, sys_prompt, user_prompt, **_kw):
        if spec == "stage1/selector":
            return LlmResponse(json.dumps({"highlights": [{
                "url": "https://example.test/new-item",
                "title": "AI Agent 工具",
                "content": "详尽内容",
                "highlight": "摘要",
                "score": 0.9,
                "worthy_for_group": True,
                "topics": ["AI"],
            }]}, ensure_ascii=False), spec, "test")
        assert sys_prompt == SHARE_SYSTEM
        body = json.loads(user_prompt)
        stage2_payloads[body["group_persona"]] = body
        return LlmResponse(json.dumps({"copies": {"https://example.test/new-item": "刚看到一个新工具"}}, ensure_ascii=False), spec, "test")

    await run_x_radar(
        cfg, {}, dry_run=False,
        collect=AsyncMock(return_value=[{
            "url": "https://example.test/new-item",
            "author": "A",
            "handle": "a",
            "text": "AI Agent 工具",
            "timestamp": AT_UTC.isoformat(),
        }]),
        model_invoke=fake_model,
        notifier=SimpleNamespace(deliver=AsyncMock(return_value=DeliveryResult(True, True)), send_photos=AsyncMock()),
        sender=AsyncMock(return_value=True),
        at=AT_UTC,
    )

    wx_payload = stage2_payloads["实验室群"]
    assert len(wx_payload["recent_group_shares"]) == 1
    assert wx_payload["recent_group_shares"][0]["status"] == "sent"
    assert wx_payload["recent_group_shares"][0]["url"] == "https://example.test/museum-old"
    assert [m["text"] for m in wx_payload["recent_group_chat"]] == ["群里已经讨论过华为 ISSCC 论文了"]

    qq_payload = stage2_payloads["老同学群"]
    assert len(qq_payload["recent_group_shares"]) == 1
    assert qq_payload["recent_group_shares"][0]["status"] == "pending"
    assert qq_payload["recent_group_shares"][0]["url"] == "https://example.test/qq-pending"
    assert [m["text"] for m in qq_payload["recent_group_chat"]] == ["刚聊完这波 Agent 新工具"]


@pytest.mark.asyncio
async def test_drain_x_radar_queue_cancels_duplicate_story_and_group_chat_topics(tmp_path):
    assert not _is_similar_radar_story(
        "刚看到有帖子称 OpenAI 上传了数学论文，声称把 n×n 矩阵乘法的复杂度精确确定为 Θ(n^2.25)。",
        "刚刷到有人称 OpenAI GPT-5.4 推理模型独立解决了矩阵乘法的一个经典难题，给出的指数是 9/4。",
    )
    assert _is_similar_radar_story(
        "OpenAI 发布 GPT-5.4 的矩阵乘法论文。",
        "OpenAI 用 GPT-5.4 解出了一个经典难题。",
    )
    assert _is_similar_radar_story(
        "华为今年展示五层混合键合与逻辑芯片堆叠技术。",
        "在会场看到五层混合键合与逻辑芯片堆叠技术。",
    )
    assert not _is_similar_radar_story(
        "OpenAI 推理模型独立解决了矩阵乘法难题，给出的指数是 9/4。",
        "OpenAI 推出新的实时语音 API 模型，延迟降到 200ms 以内。",
    )
    assert not _is_similar_radar_story(
        "华为将在 ISSCC 2027 展示五层混合键合 HBM 与逻辑芯片 3D 堆叠技术。",
        "华为在美被判 12 项罪名中 10 项成立，涉及银行欺诈与商业秘密。",
    )

    core_db_path = tmp_path / "core.db"
    _init_core_db(core_db_path)
    with sqlite3.connect(core_db_path) as db:
        _insert_event(
            db, "qq_chat_1", channel_id="qq_owner", place_id="group:fixture-team",
            occurred_at=(AT_UTC - timedelta(hours=1)).isoformat(),
            sender_name="小周同学",
            text="刚才聊的那个 OpenAI GPT-5.4 9/4 矩阵乘法证明，其实就是省理论乘法次数的银河算法。",
        )
        _insert_event(
            db, "wx_bot", channel_id="wechat", place_id="fixture-lab@chatroom",
            occurred_at=(AT_UTC - timedelta(hours=1)).isoformat(), sender_name="Radar", bot=True,
            text="华为将在 ISSCC 2027 展示五层混合键合 HBM 与逻辑芯片 3D 堆叠技术。",
        )

    state_db = tmp_path / "state.db"
    state = State(state_db)
    # Earlier sent story to WX_GROUP (OpenAI matrix multiplication Θ(n^2.25))
    state.enqueue_radar_shares(WX_GROUP, [{
        "id": "xsh_sent_wx",
        "batch_id": "b0",
        "url": "https://x.com/user1/status/100",
        "text": "有帖子称 OpenAI GPT-5.4 上传数学论文，把 n×n 矩阵乘法的复杂度确定为 Θ(n^2.25)。",
        "photos": [],
        "image_first": False,
        "is_route": True,
        "score": 0.9,
        "due_at": AT_UTC - timedelta(hours=3),
        "expires_at": AT_UTC + timedelta(hours=10),
        "created_at": AT_UTC - timedelta(hours=3),
    }], max_pending=5, at=AT_UTC - timedelta(hours=3))
    state.complete_radar_share(
        "xsh_sent_wx", batch_id="b0", target=WX_GROUP, url="https://x.com/user1/status/100",
        at=AT_UTC - timedelta(hours=2), group_day="2026-11-25", is_route=True,
    )
    # Later queued duplicate story (9/4 wording) + a distinct Huawei story for WX_GROUP
    state.enqueue_radar_shares(WX_GROUP, [{
        "id": "xsh_dup_wx",
        "batch_id": "b1",
        "url": "https://x.com/user2/status/200",
        "text": "有人称 OpenAI GPT-5.4 推理模型独立解决了矩阵乘法难题，给出的指数是 9/4。",
        "photos": [],
        "image_first": False,
        "is_route": True,
        "score": 0.9,
        "due_at": AT_UTC - timedelta(minutes=5),
        "expires_at": AT_UTC + timedelta(hours=10),
        "created_at": AT_UTC - timedelta(hours=1),
    }, {
        "id": "xsh_distinct_wx",
        "batch_id": "b1",
        "url": "https://example.test/huawei-isscc",
        "text": "华为将在 ISSCC 2027 展示五层混合键合 HBM 与逻辑芯片 3D 堆叠技术。",
        "photos": [],
        "image_first": False,
        "is_route": True,
        "score": 0.85,
        "due_at": AT_UTC + timedelta(minutes=30),
        "expires_at": AT_UTC + timedelta(hours=10),
        "created_at": AT_UTC - timedelta(hours=1),
    }], max_pending=5, at=AT_UTC - timedelta(hours=1))
    # Queued item for QQ_GROUP whose topic was already discussed in paired qq_owner group chat
    state.enqueue_radar_shares(QQ_GROUP, [{
        "id": "xsh_chatdup_qq",
        "batch_id": "b1",
        "url": "https://x.com/user3/status/300",
        "text": "Deedy 转述 OpenAI GPT-5.4 发布 111 页证明，称矩阵乘法指数 ω 恰好等于 9/4。",
        "photos": [],
        "image_first": False,
        "is_route": True,
        "score": 0.9,
        "due_at": AT_UTC - timedelta(minutes=5),
        "expires_at": AT_UTC + timedelta(hours=10),
        "created_at": AT_UTC - timedelta(hours=1),
    }], max_pending=5, at=AT_UTC - timedelta(hours=1))

    cfg = XRadarConfig(
        enabled=True,
        core_db_path=core_db_path,
        state_db_path=str(state_db),
        dedup_lookback_hours=120.0,
        group_chat_lookback_hours=48.0,
        drip_min_gap_minutes=40,
        drip_quiet_start_hour=23,
        drip_quiet_end_hour=9,
        group_routes=[
            {"target": WX_GROUP, "topics": ["AI"], "require_group_copy": True, "tone_hint": "实验室群"},
            {"target": QQ_GROUP, "topics": ["AI"], "include_url": False,
             "chat_place_keys": [QQ_OWNER_PLACE], "require_group_copy": True, "tone_hint": "老同学群"},
        ],
    )
    sender = AsyncMock(return_value=True)

    res1 = await drain_x_radar_queue(cfg, sender=sender, at=AT_UTC)
    assert res1["cancelled"] == 2
    assert res1["sent"] == 0
    assert sender.await_count == 0
    rows = {r["id"]: r["status"] for r in state.list_radar_share_queue(status=None)}
    assert rows["xsh_dup_wx"] == "cancelled"
    assert rows["xsh_chatdup_qq"] == "cancelled"
    assert rows["xsh_distinct_wx"] == "pending"

    # Distinct story is still delivered normally once due
    res2 = await drain_x_radar_queue(cfg, sender=sender, at=AT_UTC + timedelta(minutes=35))
    assert res2["sent"] == 1
    assert res2["cancelled"] == 0
    assert sender.await_count == 1
    assert state.list_radar_share_queue(status="sent")[-1]["id"] == "xsh_distinct_wx"
