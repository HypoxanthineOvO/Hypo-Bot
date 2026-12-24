from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml

from adapters.wechat.tests.fake_hypo_wechat import agent_message, local_message
from hypo_agent.config.loader import load
from hypo_agent.config.models import Channel
from hypo_agent.config.proactive import MPAccountConfig, MPRadarConfig
from hypo_agent.config.runtime import CapabilitiesConfig
from hypo_agent.proactive.cli import run_job
from hypo_agent.proactive.mp_radar import run_mp_radar
from hypo_agent.proactive.state import State
from hypo_agent.schema import AdapterSent, TelegramNotifyRequest

AT = datetime(2026, 11, 20, 2, tzinfo=timezone.utc)
GH = "gh_a"
BASE = "https://mp.weixin.qq.com/s"
ROOT = Path(__file__).resolve().parents[3]


def article(name, **kw):
    return dict(title="AI " + name, des="短摘要", url=BASE + "/" + name) | kw


def push(mid, *items, place=GH, local=False, sender=None):
    row = (local_message if local else agent_message)(mid, place, sender or place, "")
    row["metadata"]["app"] = dict(article(str(mid)), sourceName="测试号", items=list(items))
    return row


def page(*rows, **kw):
    return dict(items=list(rows), nextCursor=None, bizCoverage="complete") | kw


@pytest.fixture
def radar(tmp_path, monkeypatch):
    snapshot = load(ROOT / "config")
    cfg = snapshot.proactive.mp_radar = MPRadarConfig(
        enabled=True, accounts={"wechat": {"allow": [GH]}}, state_db_path=str(tmp_path / "mp.db"))
    for name in ("wechat", "wechat_owner", "tg"):
        snapshot.channels.channels.append(Channel(
            id=name, endpoint="http://adapter.test/" + name, token="fixture",
            self_account=name, seen_from="owner" if name == "wechat_owner" else "assistant"))
    snapshot.gate.owner_private_places = ["tg:-20"]
    (tmp_path / "wechat.yaml").write_text(yaml.safe_dump({"channels": [
        {"account": "wechat", "channel_id": "wechat"},
        {"account": "wechat-local", "channel_id": "wechat_owner"}]}))
    topics = tmp_path / "topics.json"
    topics.write_text(json.dumps({"chat_id": -20, "topics": {"content": {"thread_id": 55, "name": "订阅"}}}))
    telegram = tmp_path / "telegram.yaml"
    telegram.write_text(yaml.safe_dump({"channels": [
        {"allowed_chat_ids": [-20], "topics_file": str(topics), "token_env_file": "unused"}]}))
    monkeypatch.setenv("HYPO_TELEGRAM_CONFIG", str(telegram))
    monkeypatch.setenv("HYPO_TELEGRAM_TOPICS_FILE", str(topics))
    snapshot.capabilities = CapabilitiesConfig.model_validate(yaml.safe_load(
        (ROOT / "docs/media-radar.capabilities.example.yaml").read_text()))
    r = SimpleNamespace(snapshot=snapshot, cfg=cfg, state=State(cfg.state_db_path),
                        pages=[], reads=[], bodies=[], replies=[], sent=[], receipts=[])

    def handle(request):
        if request.url.path.endswith("/v1/wechat/messages"):
            assert request.method == "GET" and request.url.params["limit"] == "200"
            r.reads.append(request.url)
            data = r.pages.pop(0)
            if isinstance(data, int):
                return httpx.Response(data)
            return httpx.Response(200, json=data, headers={"Set-Cookie": "private=test; Path=/"})
        if request.url.path == "/call":
            assert "authorization" not in request.headers and "cookie" not in request.headers
            call = json.loads(request.content)
            assert call["capability_id"] == "wechat.article.read"
            r.bodies.append(call["args"])
            return httpx.Response(200, json=r.replies.pop(0))
        assert request.method == "POST" and request.url.path == "/tg/v1/notify"
        body = TelegramNotifyRequest.model_validate_json(request.content)
        assert body.place_id == "-20:55" and body.topic == "content" and body.snd_id.startswith("mp-radar:")
        r.sent.append(body)
        receipt = r.receipts.pop(0) if r.receipts else AdapterSent(channel_message_id="77").model_dump()
        return httpx.Response(200, json=receipt)

    async def run(*pages, at=AT, dry_run=False):
        r.pages.extend(pages)
        return await run_mp_radar(snapshot, tmp_path, dry_run=dry_run, at=at,
                                  transport=httpx.MockTransport(handle))

    r.run = run
    return r


async def test_empty_deny_and_cli(radar, tmp_path):
    r = radar
    r.cfg.accounts = {}
    assert not (await run_job("mp_radar", r.snapshot, tmp_path, dry_run=True))["sent"]
    r.cfg.accounts["wechat"] = MPAccountConfig(allow=[GH], deny=[GH])
    await r.run()
    assert not r.reads and not r.state.path.exists()


@pytest.mark.parametrize("field", ["summary", "des", "digest", "description"])
async def test_agent_link_without_biz_coverage(radar, field):
    link = {"title": "新闻", "url": BASE + "/news?private=1", field: "AI 简介", "sourceName": "测试号"}
    row = agent_message(1, GH, GH, "")
    row["metadata"] = {"link": link}
    excluded = dict(push(2), metadata={"app": {}, "link": dict(link, title="抽奖", url=BASE + "/ad")})
    invalid = dict(push(3), metadata={"link": dict(link, url="https://example.com/s/news")})
    result = await radar.run(dict(items=[row, excluded, invalid], nextCursor=None,
                                  coverage={"databases": ["messages"], "partial": False}))
    assert result["sent"] == 1 and not result["failures"]
    text = radar.sent[0].text
    assert all(value in text for value in ("新闻", "测试号", "AI 简介", BASE + "/news"))
    assert "private" not in text


async def test_app_takes_priority_over_link(radar):
    row = push(1, local=True)
    row["metadata"]["link"] = article("other")
    radar.cfg.accounts = {"wechat-local": MPAccountConfig(allow=[GH])}
    result = await radar.run(page(row))
    assert result["sent"] == 1 and "AI 1" in radar.sent[0].text


async def test_multi_filter_forward_and_paging(radar):
    r = radar
    r.cfg.accounts["wechat"].allow.extend(["peer", "group@chatroom"])
    row = push(1, article("a"), article("b", title="新闻", des="agent 简介"),
               article("c", des="抽奖"), article("d", title="其他"),
               article("e", url=BASE.replace(".com", ".com.bad")),
               article("f", url=BASE.replace("https", "http")), article("g", url=BASE + "omething"))
    newer = push(2)
    newer["timestamp"] = AT.isoformat()
    result = await r.run(page(row, push(3, sender="peer"), dict(push(4), direction="outgoing"), nextCursor="p"),
                         page(newer), page(push(5, place="peer")))
    assert result["sent"] == 3 and not result["failures"]
    assert [s.text.split("</b>")[0] for s in r.sent] == ["<b>AI 2", "<b>AI a", "<b>新闻"]
    assert all("测试号" in s.text and "原文" in s.text for s in r.sent)
    assert r.reads[1].params["cursor"] == "p" and len(r.reads) == 3


@pytest.mark.parametrize("bad, failure", [
    (page(hasMore=True), "invalid_response"),
    (page(bizCoverage="partial"), "incomplete_history"),
    (dict(items=[push(2)], nextCursor=None, coverage={"databases": ["messages"], "partial": True}),
     "incomplete_history"),
    (503, "wechat_read_failed"),
    (page(push(2), nextCursor="p"), "invalid_response"),
    (page(push(2, place="peer")), "invalid_response"),
    (page(push(2), coverage=[]), "invalid_response"),
    (page(push(2), bizCoverage={"status": "ok", "shards": []}), "invalid_response"),
    (page(push(2), bizCoverage={"status": "partial"}), "incomplete_history"),
    (page(push(2), bizCoverage={"status": "ok", "shards": {}}), "incomplete_history"),
    (page(push(2), bizCoverage={"status": "ok", "shards": {"biz_message_0": "unavailable"}}),
     "incomplete_history"),
])
async def test_missing_page_preserves_watermark(radar, bad, failure):
    r = radar
    await r.run(page())
    result = await r.run(page(push(1), nextCursor="p"), bad, at=AT + timedelta(hours=1))
    assert result["failures"] == [failure]
    assert r.state.mp_cursor("wechat", GH) == AT and not r.sent and not r.state.pending_mp()


async def test_window_overlap_and_backlog(radar):
    r = radar
    r.cfg.max_per_run = 1
    old = dict(push(1), timestamp=(AT - timedelta(hours=25)).isoformat())
    await r.run(page(old, push(2), push(3)))
    assert len(r.state.pending_mp()) == 1 and "AI 2" in r.sent[0].text
    await r.run(page(push(2), push(4)), at=AT + timedelta(hours=30))
    assert len(r.state.pending_mp()) == 1 and "AI 3" in r.sent[1].text
    await r.run(page())
    assert "AI 4" in r.sent[2].text and not r.state.pending_mp()


async def test_cross_account_identity_and_ack_retry(radar):
    r = radar
    r.cfg.accounts["wechat-local"] = MPAccountConfig(allow=[GH])
    url = BASE + "?__biz=abc&mid=12&idx=1&sn="
    pages = [page(push(1, article("a", url=url + "a"))),
             page(push(2, article("b", url=url + "b"), local=True))]
    r.receipts.append({"core_ok": True, "tg_ok": False})
    assert (await r.run(*pages))["failures"] == ["telegram_unconfirmed"]
    assert len(r.state.pending_mp()) == 1 and not r.state.pending_radar()
    assert (await r.run(*pages))["sent"] == 1 and r.sent[0] == r.sent[1]
    assert not (await r.run(*pages))["sent"] and not r.state.pending_mp()


@pytest.mark.parametrize("reason", ["private", "topic", "disabled"])
async def test_no_owner_no_send(radar, reason):
    r = radar
    if reason == "private":
        r.snapshot.gate.owner_private_places = ["tg:-21"]
    elif reason == "topic":
        r.cfg.tg_topic = "unknown"
    else:
        r.cfg.owner_only = False
    assert (await r.run(page(push(1))))["failures"] and not r.sent
    if reason != "disabled":
        assert len(r.state.pending_mp()) == 1


async def test_body_human_preserves_card_and_stops(radar):
    r = radar
    r.cfg.fetch_body = True
    r.cfg.max_body_per_run = 3
    r.replies = [{"status": "needs_human"}]
    result = await r.run(page(push(1), push(2)))
    assert r.bodies == [{"url": BASE + "/1"}] and result["failures"] == ["needs_human"]
    assert len(r.sent) == 2 and all("短摘要" in s.text for s in r.sent)


async def test_body_limit(radar):
    r = radar
    r.cfg.fetch_body = True
    r.replies = [{"markdown": "补充正文"}]
    await r.run(page(push(1, article("a", des="足" * 50)), push(2), push(3)))
    assert r.bodies == [{"url": BASE + "/2"}] and "补充正文" in r.sent[1].text


async def test_dry_run(radar):
    r = radar
    r.cfg.fetch_body = True
    result = await r.run(page(push(1)), dry_run=True)
    assert "AI 1" in result["preview"][0] and not r.sent and not r.bodies
    assert not r.state.path.exists() and not list(r.state.path.parent.glob("*.lock"))


async def test_backlog_enrich_on_delivery_and_freeze_retry(radar):
    r = radar
    r.cfg.fetch_body = True
    r.cfg.max_per_run = 1
    r.replies = [{"text": "第一篇"}, {"text": "第二篇"}]
    await r.run(page(push(1), push(2)))
    r.receipts.append({"channel_message_id": ""})
    await r.run(page())
    await r.run(page())
    assert len(r.bodies) == 2 and r.sent[1] == r.sent[2] and "第二篇" in r.sent[2].text


async def test_denied_backlog_and_partial_coverage(radar):
    r = radar
    r.receipts.append({"channel_message_id": ""})
    await r.run(page(push(1)))
    r.cfg.accounts["wechat"].deny = [GH]
    r.cfg.accounts["wechat"].allow.append("gh_other")
    await r.run(page(coverage={"partial": True}))
    assert not r.state.mp_cursor("wechat", "gh_other")
    assert len(r.sent) == 1 and len(r.state.pending_mp()) == 1


async def test_fallback_url_and_reader_privacy(radar):
    r = radar
    r.cfg.fetch_body = True
    r.replies = [{"status": "ok", "markdown": "正文"}]
    one = BASE + "?mid=11&sn=abc&scene=3&pass_ticket=private"
    two = BASE + "?sn=abc&mid=11#rd"
    result = await r.run(page(push(1, article("a", url=one), article("b", url=two),
                                   article("c", url=BASE + "?sn=def&mid=11"))))
    assert result["sent"] == 2 and r.bodies == [{"url": BASE + "?mid=11&sn=abc"}]
    assert "private" not in r.sent[0].text


async def test_adapter_logs_and_missing_local_coverage(radar, caplog):
    r = radar
    r.cfg.accounts = {"wechat-local": MPAccountConfig(allow=[GH])}
    with caplog.at_level("INFO", logger="httpx"):
        result = await r.run(page(push(1, local=True), bizCoverage={"status": "absent"}))
    assert GH not in caplog.text and result["failures"] == ["incomplete_history"]
    assert not r.state.mp_cursor("wechat-local", GH)


async def test_business_shard_and_exact_sender(radar):
    r = radar
    r.cfg.accounts = {"wechat": MPAccountConfig(allow=["legacy"])}
    row = push(1, place="legacy")
    row["sourceIds"]["shard"] = "biz_message_0"
    await r.run(page(row, dict(row, id="different", senderId="peer")))
    assert len(r.sent) == 1


async def test_partial_delivery_confirmed_individually(radar):
    r = radar
    r.receipts = [{"channel_message_id": "4"}, {"channel_message_id": ""}]
    result = await r.run(page(push(1), push(2)))
    assert result["sent"] == 1 and len(r.state.pending_mp()) == 1
    await r.run(page(push(1), push(2)))
    assert len(r.sent) == 3 and r.sent[2] == r.sent[1]


async def test_local_snapshot_articles(radar):
    r = radar
    r.cfg.accounts = {"wechat-local": MPAccountConfig(allow=[GH])}
    coverage = dict(coverage="per_database_snapshot",
                    bizCoverage={"status": "ok", "shards": {"biz_message_0": "ok"}})
    url = "http://mp.weixin.qq.com/s?__biz=abc&mid=12&idx="
    first = dict(title="头条", summary="AI 新闻", pubTime="1794711019", sourceName="测试号",
                 url=url + "1&sn=a&scene=1&xtrack=tracking")
    second = dict(first, title="次条", url=url + "2&sn=b")
    newest = dict(push(1, first, second, local=True), timestamp=AT.isoformat())
    duplicate = dict(first, title="旧标题", url=BASE + "?mid=12&idx=1&__biz=abc&sn=c")
    older = push(2, duplicate, article("older"), local=True)
    result = await r.run(page(newest, nextCursor="older", **coverage), page(older, **coverage),
                         dry_run=True)
    assert r.reads[1].params["cursor"] == "older"
    assert result["matched"] == 3 and not result["failures"]
    assert [card.splitlines()[0] for card in result["preview"]] == ["头条", "次条", "AI older"]
    assert "AI 新闻" in result["preview"][0]
    assert result["preview"][0].endswith(BASE + "?__biz=abc&mid=12&idx=1&sn=a")


async def test_opt_in_group_feed_survives_tg_confirmation_without_double_send(radar, tmp_path, monkeypatch):
    from functools import partial
    from unittest.mock import AsyncMock
    from hypo_agent.config.proactive import XRadarConfig
    from hypo_agent.proactive import cli
    from hypo_agent.proactive.llm import LlmResponse
    from hypo_agent.proactive.mp_radar import group_candidates
    from hypo_agent.proactive.x_radar import run_x_radar

    r = radar
    await r.run(page(dict(push(1), timestamp=AT.isoformat())))
    assert not r.state.recent_mp_candidates(AT)
    r.cfg.feed_into_group_radar = True
    cover = "https://mmbiz.qpic.cn/model.jpg"
    row = push(2, article("model", thumbnailUrl=cover + "#crop"), article("ad", des="抽奖"))
    await r.run(page(dict(row, timestamp=AT.isoformat())))
    assert group_candidates(r.cfg, AT)[0]["thumbnail_url"] == cover
    assert len(r.sent) == 2 and not r.state.pending_mp()
    r.snapshot.proactive.x_radar = XRadarConfig(
        enabled=True, model="test/select", group_routes=[{"target": "wechat:lab"}],
        state_db_path=str(tmp_path / "group.db"))
    url = BASE + "/model"
    model = AsyncMock(return_value=LlmResponse(json.dumps({"highlights": [
        dict(url=url, title="AI model", highlight="模型已开源", score=.9, worthy_for_group=True)
    ]}), "radar", "test"))
    monkeypatch.setattr(cli, "run_x_radar", partial(run_x_radar, model_invoke=model))
    sender = AsyncMock(return_value=True)
    result = await run_job("x_radar", r.snapshot, tmp_path, sender=sender, at=AT + timedelta(hours=1))
    assert result["materials"][0]["source_kind"] == "mp"
    assert result["materials"][0]["collected_at"] == AT.isoformat()
    assert GH not in model.await_args.args[3]
    sender.assert_awaited_once()
    assert url in sender.await_args.args[2]
    assert sender.await_args.kwargs["thumbnail_url"] == cover
    assert not group_candidates(r.cfg, AT + timedelta(hours=25))
    r.cfg.accounts["wechat"].deny = [GH]
    assert not group_candidates(r.cfg, AT)


def test_expand_cover_precedence(radar):
    from hypo_agent.proactive.mp_radar import _expand

    row = push(1, article("model", thumbnailUrl="https://localhost/cover"))
    app = row["metadata"]["app"]
    app["thumburl"] = "//cdn.example/app.jpg"
    row["metadata"]["link"] = {"cover_1_1": "//cdn.example/link.jpg"}

    def cover():
        item, = _expand(radar.cfg, "wechat", GH, row, AT)
        return item["thumbnail_url"]

    assert cover() == "https://cdn.example/app.jpg"
    del app["thumburl"]
    assert cover() == "https://cdn.example/link.jpg"
    app["items"][0]["cover"] = "//cdn.example/item.jpg"
    assert cover() == "https://cdn.example/item.jpg"


def test_secondary_article_does_not_inherit_headline_cover(radar):
    from hypo_agent.proactive.mp_radar import _expand

    row = push(1, article("first"), article("second"), article("third", cover="//cdn.example/third.jpg"))
    row["metadata"]["app"]["thumburl"] = "//cdn.example/app.jpg"
    row["metadata"]["link"] = {"cover": "//cdn.example/link.jpg"}
    items = _expand(radar.cfg, "wechat", GH, row, AT)
    assert [item["thumbnail_url"] for item in items] == [
        "https://cdn.example/app.jpg", None, "https://cdn.example/third.jpg",
    ]
