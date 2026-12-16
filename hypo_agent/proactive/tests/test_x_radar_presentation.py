from datetime import datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from hypo_agent.ops_notify import DeliveryResult
from hypo_agent.config.models import ChannelsConfig, XRadarConfig, XRadarGroupRoute
from hypo_agent.proactive.cli import adapter_sender, core_sender
from hypo_agent.proactive.llm import LlmResponse
from hypo_agent.proactive.state import State, stable_key
from hypo_agent.proactive.x_radar import (
    Highlight,
    format_group_item,
    format_tg_item,
    matches_route,
    resolve_group_routes,
    run_x_radar,
)

AT = datetime(2026, 11, 24, 18, 20, tzinfo=ZoneInfo("Asia/Shanghai"))
FAMILY = "wechat:family@chatroom"
LAB = "wechat:lab@chatroom"


def test_format_tg_and_group_items_strip_bullets_and_respect_include_url():
    item = Highlight(
        title="Sirius Core 开源",
        content="机器素材详尽正文。",
        highlight="• 这是面向人类阅读的一句话介绍。",
        url="https://developer.nvidia.com/blog/sirius",
        score=0.9,
        worthy_for_group=True,
        group_copy={
            stable_key(FAMILY)[:12]: "• 这是给爸妈的白话版本 https://developer.nvidia.com/blog/sirius",
            stable_key(LAB)[:12]: "NVIDIA 推出 Sirius Core 扩展，可在 DuckDB 上直接用 GPU 执行大表查询。",
        },
    )
    html_text, plain_text = format_tg_item(item)
    assert not plain_text.startswith("•")
    assert "<b>Sirius Core 开源</b>" in html_text
    assert "\n\n这是面向人类阅读的一句话介绍。\n\n原文：https://developer.nvidia.com/blog/sirius" in plain_text

    tweet_item = item.model_copy(update={"url": "https://x.com/example/status/42"})
    assert "原帖：https://x.com/example/status/42" in format_tg_item(tweet_item)[1]

    family_route = XRadarGroupRoute(target=FAMILY, include_url=False, require_group_copy=True)
    family_msg = format_group_item(item, family_route, stable_key(FAMILY)[:12])
    assert family_msg == "这是给爸妈的白话版本"
    assert "https://" not in family_msg

    lab_route = XRadarGroupRoute(target=LAB, include_url=True, require_group_copy=True)
    lab_msg = format_group_item(item, lab_route, stable_key(LAB)[:12])
    assert lab_msg.endswith("\nhttps://developer.nvidia.com/blog/sirius")


def test_disabled_routes_and_require_group_copy_filter(tmp_path):
    cfg = XRadarConfig(
        enabled=True,
        state_db_path=str(tmp_path / "state.db"),
        group_routes=[
            {"target": LAB, "enabled": False, "topics": ["AI"]},
            {"target": FAMILY, "enabled": True, "topics": ["AI"], "require_group_copy": True},
        ],
    )
    assert list(resolve_group_routes(cfg)) == [FAMILY]
    assert set(resolve_group_routes(cfg, include_disabled=True)) == {LAB, FAMILY}

    item_without_copy = Highlight(
        title="开发者底层测试",
        highlight="开发者测试框架更新。",
        url="https://example.test/dev",
        score=0.95,
        worthy_for_group=True,
        topics=["AI"],
    )
    family_route = resolve_group_routes(cfg)[FAMILY]
    assert not matches_route(item_without_copy, family_route)

    item_with_copy = item_without_copy.model_copy(
        update={"group_copy": {stable_key(FAMILY)[:12]: "国内新发布的智能工具更省电更快了。"}}
    )
    assert matches_route(item_with_copy, family_route)


async def test_materials_saved_and_deduped_across_sqlite_and_jsonl(tmp_path):
    jsonl = tmp_path / "archive" / "materials.jsonl"
    cfg = XRadarConfig(
        enabled=True,
        model="test/radar",
        state_db_path=str(tmp_path / "state.db"),
        materials_jsonl_path=str(jsonl),
        target_urls=["https://x.com/home"],
        rss_feeds=[{"url": "https://feeds.example.test/public/rss?ch=main&lang=zh"}],
        group_routes=[{"target": FAMILY, "topics": ["AI"], "include_url": False, "require_group_copy": True,
                       "tone_hint": "家庭群白话"}],
    )
    rss_url = "https://feeds.example.test/public/1"
    raw_post = {
        "url": rss_url, "author": "示例新闻", "handle": "示例新闻",
        "text": "原文报道全文与数据指标：性能提升 3 倍，成本降低 50%。", "timestamp": "2026-11-24T10:00:00Z",
        "source": "rss", "feed_name": "示例新闻", "topics": ["AI"],
    }
    collect = AsyncMock(return_value=[])
    collect_rss = AsyncMock(return_value=[raw_post])
    model = AsyncMock(return_value=LlmResponse(json.dumps({"highlights": [{
        "title": "大模型推理成本大幅下降",
        "content": "详细机器素材：新方案在真实基准下实现 3 倍吞吐提升与 50% 成本下降，附完整数据来源与边界说明。",
        "highlight": "新方案把推理速度拉高 3 倍，同时省了一半算力成本。",
        "url": rss_url,
        "score": 0.88,
        "worthy_for_group": True,
        "topics": ["AI"],
        "group_copy": {stable_key(FAMILY)[:12]: "最近人工智能运行成本又降了一半，以后日常用各类智能软件会更便宜也更快。"},
    }]}, ensure_ascii=False), "radar", "test"))
    notifier = SimpleNamespace(deliver=AsyncMock(return_value=DeliveryResult(True, True)), send_photos=AsyncMock())
    sender = AsyncMock(return_value=True)

    dry = await run_x_radar(cfg, {}, dry_run=True, collect=collect, collect_rss=collect_rss,
                            model_invoke=model, notifier=notifier, sender=sender, at=AT)
    assert not jsonl.exists()
    assert not State(cfg.state_db_path).path.exists()
    assert len(dry["materials"]) == 1
    assert dry["preview"]["groups"][FAMILY][0]["text"].startswith("最近人工智能运行成本")
    assert "https://" not in dry["preview"]["groups"][FAMILY][0]["text"]

    # Real run persists material to SQLite + JSONL and delivers per-item without URL
    await run_x_radar(cfg, {}, dry_run=False, collect=collect, collect_rss=collect_rss,
                      model_invoke=model, notifier=notifier, sender=sender, at=AT)
    rows = State(cfg.state_db_path).list_materials()
    assert len(rows) == 1
    assert rows[0]["raw_excerpt"].startswith("原文报道全文与数据指标")
    assert "3 倍吞吐提升" in rows[0]["content"]
    lines = jsonl.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["id"] == rows[0]["id"]
    # Repeated save_materials ignores duplicates in both SQLite and JSONL
    assert State(cfg.state_db_path).save_materials(rows, jsonl_path=jsonl) == 0
    assert len(jsonl.read_text(encoding="utf-8").splitlines()) == 1
    assert "https://" not in sender.await_args.args[2]


async def test_core_and_adapter_sender_support_image_first_ordering(ctx, tmp_path):
    photo = tmp_path / "tweet.png"
    photo.write_bytes(b"\x89PNG\r\n\x1a\nfake")

    send_core = core_sender(ctx)
    assert await send_core("console", "owner", "先图后文", "img-first", image_paths=[str(photo)], image_first=True)
    stored = ctx.store.sends.require("snd_proactive_img-first")
    assert [part.type for part in stored.content] == ["file", "text"]

    captured = {}

    def handler(request):
        captured["payload"] = json.loads(request.content.decode())
        return httpx.Response(200, json={"channel_message_id": "wx_1"})

    snapshot = SimpleNamespace(
        channels=ChannelsConfig.model_validate({
            "channels": [{"id": "wechat", "kind": "real", "self_account": "wechat",
                          "endpoint": "https://adapter.example.test", "token": "tok", "seen_from": "assistant"}]
        })
    )
    send_adapter = adapter_sender(snapshot, files_root=tmp_path / "files")
    orig_client = httpx.AsyncClient
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(httpx, "AsyncClient", lambda **kw: orig_client(**kw, transport=httpx.MockTransport(handler)))
        assert await send_adapter("wechat", "room@chatroom", "引用配图", "k1",
                                  image_paths=[str(photo)], image_first=True)
    assert [part["type"] for part in captured["payload"]["content"]] == ["file", "text"]


async def test_partial_item_failure_resumes_without_resending_first_item(tmp_path):
    cfg = XRadarConfig(
        enabled=True,
        model="test/radar",
        state_db_path=str(tmp_path / "state.db"),
        group_routes=[{"target": LAB, "topics": ["AI"], "max_items_per_run": 2, "daily_cap": 2}],
    )
    items = [
        {"url": "https://x.com/example/status/101", "title": "条目一", "content": "详尽内容1",
         "highlight": "背景说明1", "score": 0.9, "worthy_for_group": True, "topics": ["AI"]},
        {"url": "https://x.com/example/status/102", "title": "条目二", "content": "详尽内容2",
         "highlight": "背景说明2", "score": 0.85, "worthy_for_group": True, "topics": ["AI"]},
    ]
    collect = AsyncMock(return_value=[{"url": item["url"], "author": "a", "handle": "h",
                                       "text": item["title"], "timestamp": AT.isoformat()} for item in items])
    model = AsyncMock(return_value=LlmResponse(json.dumps({"highlights": items}, ensure_ascii=False), "radar", "test"))
    notifier = SimpleNamespace(deliver=AsyncMock(return_value=DeliveryResult(True, True)), send_photos=AsyncMock())
    sender = AsyncMock(side_effect=[True, False, True])

    with pytest.raises(RuntimeError, match="x_radar_share_unconfirmed"):
        await run_x_radar(cfg, {}, collect=collect, model_invoke=model, notifier=notifier, sender=sender, at=AT)

    assert State(cfg.state_db_path).radar_group_count(LAB, "2026-11-24") == 1
    collect.return_value = []
    await run_x_radar(cfg, {}, collect=collect, model_invoke=model, notifier=notifier, sender=sender, at=AT)
    assert State(cfg.state_db_path).radar_group_count(LAB, "2026-11-24") == 2
    assert sender.await_count == 3
    assert "条目一" in sender.await_args_list[0].args[2]
    assert "条目二" in sender.await_args_list[2].args[2]


async def test_share_model_rewrites_group_copy_with_persona_and_can_skip_unsuitable_items(tmp_path):
    url_keep = "https://x.com/example/status/201"
    url_drop = "https://x.com/example/status/202"
    cfg = XRadarConfig(
        enabled=True,
        model="stage1/selector",
        share_model="stage2/writer",
        state_db_path=str(tmp_path / "state.db"),
        group_routes=[
            {"target": LAB, "topics": ["AI"], "require_group_copy": True,
             "tone_hint": "实验室小助手，第一人称推荐分享，正常使用专业术语"},
            {"target": FAMILY, "topics": ["AI"], "include_url": False, "require_group_copy": True,
             "tone_hint": "宝叽机器人给爸妈分享，只留大众听得懂的"},
        ],
    )
    lab_key = stable_key(LAB)[:12]
    fam_key = stable_key(FAMILY)[:12]
    stage1_highlights = [
        {
            "url": url_keep, "title": "大模型推理加速方案", "content": "机器详尽摘要：延迟降低 40%，吞吐翻倍。",
            "highlight": "第三人称客观摘要。", "score": 0.9, "worthy_for_group": True, "topics": ["AI"],
            "group_copy": {lab_key: "阶段一草稿", fam_key: "阶段一家庭草稿"},
        },
        {
            "url": url_drop, "title": "Rust 编译器后端修补", "content": "LLVM bitcode 优化。",
            "highlight": "编译器底层改动。", "score": 0.85, "worthy_for_group": True, "topics": ["AI"],
            "group_copy": {lab_key: "阶段一实验草稿", fam_key: "阶段一误生成家庭草稿"},
        },
    ]

    calls = []

    async def model_invoke(spec, _providers, sys_prompt, user_prompt, **_kw):
        calls.append((spec, sys_prompt, json.loads(user_prompt)))
        if spec == "stage1/selector":
            return LlmResponse(json.dumps({"highlights": stage1_highlights}, ensure_ascii=False), spec, "test")
        assert "主体感" in sys_prompt
        req = json.loads(user_prompt)
        if "实验室" in req["group_persona"]:
            return LlmResponse(json.dumps({"copies": {
                url_keep: "刚刷到个推理引擎优化，FP8 KV cache 量化把首字延迟压低了 40%，做服务部署的同学可以顺手看下。",
                url_drop: None,
            }}, ensure_ascii=False), spec, "test")
        return LlmResponse(json.dumps({"copies": {
            url_keep: "叔叔阿姨，我刚看到一个让人工智能回话更快的办法，以后大家在手机上问问题响应会更利索。",
            url_drop: None,
        }}, ensure_ascii=False), spec, "test")

    collect = AsyncMock(return_value=[
        {"url": item["url"], "author": "a", "handle": "h", "text": item["title"], "timestamp": AT.isoformat()}
        for item in stage1_highlights
    ])
    notifier = SimpleNamespace(deliver=AsyncMock(return_value=DeliveryResult(True, True)), send_photos=AsyncMock())
    sender = AsyncMock(return_value=True)

    result = await run_x_radar(cfg, {}, collect=collect, model_invoke=model_invoke,
                               notifier=notifier, sender=sender, at=AT)
    assert [spec for spec, _, _ in calls] == ["stage1/selector", "stage2/writer", "stage2/writer"]
    assert sender.await_count == 2
    lab_call, fam_call = sender.await_args_list
    assert "刚刷到个推理引擎优化" in lab_call.args[2] and url_keep in lab_call.args[2]
    assert "叔叔阿姨，我刚看到" in fam_call.args[2] and "https://" not in fam_call.args[2]
    assert result["highlights"][0]["group_copy"][lab_key].startswith("刚刷到")
    assert result["highlights"][1].get("group_copy", {}) == {}

    # Stage 2 failure fails open without breaking delivery
    collect.return_value = [{"url": "https://x.com/example/status/203", "author": "a", "handle": "h",
                             "text": "后备", "timestamp": AT.isoformat()}]

    async def flaky_model(spec, _providers, _sys, _user, **_kw):
        if spec == "stage2/writer":
            raise RuntimeError("stage2 temporary error")
        return LlmResponse(json.dumps({"highlights": [{
            "url": "https://x.com/example/status/203", "title": "后备条目", "highlight": "后备摘要",
            "score": 0.9, "worthy_for_group": True, "topics": ["AI"],
            "group_copy": {lab_key: "阶段一保留推荐"},
        }]}, ensure_ascii=False), spec, "test")

    await run_x_radar(cfg, {}, collect=collect, model_invoke=flaky_model,
                      notifier=notifier, sender=sender, at=AT)
    assert "阶段一保留推荐" in sender.await_args_list[-1].args[2]


async def test_single_target_failure_does_not_block_other_group_routes(tmp_path):
    qq_target = "qq:group123"
    cfg = XRadarConfig(
        enabled=True,
        model="stage1/selector",
        state_db_path=str(tmp_path / "state.db"),
        group_routes=[
            {"target": qq_target, "topics": ["AI"], "include_url": False},
            {"target": LAB, "topics": ["AI"], "include_url": True},
        ],
    )
    url = "https://x.com/example/status/301"
    collect = AsyncMock(return_value=[{
        "url": url, "author": "a", "handle": "h", "text": "AI 新进展", "timestamp": AT.isoformat(),
    }])
    model = AsyncMock(return_value=LlmResponse(json.dumps({"highlights": [{
        "url": url, "title": "AI 工具开源", "highlight": "推荐这个开源项目。",
        "score": 0.9, "worthy_for_group": True, "topics": ["AI"],
    }]}, ensure_ascii=False), "stage1", "test"))
    notifier = SimpleNamespace(deliver=AsyncMock(return_value=DeliveryResult(True, True)), send_photos=AsyncMock())
    # QQ fails on first attempt, WeChat still sends immediately; on retry only QQ sends
    sender = AsyncMock(side_effect=[False, True, True])

    with pytest.raises(RuntimeError, match="x_radar_share_unconfirmed"):
        await run_x_radar(cfg, {}, collect=collect, model_invoke=model, notifier=notifier, sender=sender, at=AT)

    assert [(call.args[0], call.args[1]) for call in sender.await_args_list] == [
        ("qq", "group123"), ("wechat", "lab@chatroom"),
    ]
    assert "https://" not in sender.await_args_list[0].args[2]
    assert url in sender.await_args_list[1].args[2]

    collect.return_value = []
    await run_x_radar(cfg, {}, collect=collect, model_invoke=model, notifier=notifier, sender=sender, at=AT)
    assert [(call.args[0], call.args[1]) for call in sender.await_args_list] == [
        ("qq", "group123"), ("wechat", "lab@chatroom"), ("qq", "group123"),
    ]
    state = State(cfg.state_db_path)
    assert not state.pending_radar()
    assert (state.radar_group_count(qq_target, "2026-11-24"), state.radar_group_count(LAB, "2026-11-24")) == (1, 1)
