from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from hypo_agent.ops_notify import DeliveryResult
from hypo_agent.config.models import XRadarConfig
from hypo_agent.proactive.cli import core_sender
from hypo_agent.proactive.llm import LlmResponse
from hypo_agent.proactive.state import State, stable_key
from hypo_agent.proactive.x_radar import deliver_selection, run_x_radar
from hypo_agent.schema import PlaceCard

AT = datetime(2026, 11, 24, 12, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
LAB = "wechat:fixture-lab@chatroom"
TEAM = "wechat:small-team@chatroom"
FAMILY = "wechat:family@chatroom"


def highlight(num, title, score, *, topics=None, worthy=True, content="", group_copy=None):
    return {
        "url": f"https://x.com/example/status/{num}", "title": title, "content": content or f"{title}的详尽事实摘要",
        "highlight": "有实测数据可参考", "topics": topics, "score": score, "worthy_for_group": worthy,
        **({"group_copy": group_copy} if group_copy is not None else {}),
    }


@pytest.fixture
def radar(tmp_path):
    notifier = SimpleNamespace(deliver=AsyncMock(return_value=DeliveryResult(True, True)), send_photos=AsyncMock())
    sender = AsyncMock(return_value=True)
    collect = AsyncMock()
    model = AsyncMock()

    def config(**kwargs):
        return XRadarConfig(enabled=True, model="test/radar", state_db_path=str(tmp_path / "state.db"),
                            screenshot_dir=str(tmp_path / "shots"), max_highlights=12, **kwargs)

    async def take_shot(_config, _url, out_path):
        return str(out_path)

    screenshot = AsyncMock(side_effect=take_shot)

    async def run(cfg, items, *, at=AT, dry_run=False):
        collect.return_value = [dict(url=item["url"], author="Example", handle="example",
                                     text=item["title"], timestamp=at.isoformat()) for item in items]
        model.return_value = LlmResponse(json.dumps({"highlights": items}, ensure_ascii=False), "radar", "test")
        return await run_x_radar(cfg, {}, at=at, dry_run=dry_run, notifier=notifier, sender=sender, collect=collect,
                                 model_invoke=model, screenshot_fn=screenshot)

    return SimpleNamespace(config=config, run=run, sender=sender, notifier=notifier, model=model, screenshot=screenshot)


async def test_routed_groups_get_their_ranked_topics_and_matching_screenshots(radar):
    cfg = radar.config(capture_screenshots=True, wechat_targets=[LAB], group_routes=[
        {"target": LAB, "topics": ["AI", "芯片"], "tone_hint": "保留实测指标"},
        {"target": TEAM, "topics": ["具身智能", "生物", "硬件主板"], "min_score": 0.65, "max_items_per_run": 3},
        {"target": FAMILY, "topics": ["物流", "通信", "AI"], "max_items_per_run": 3},
    ])
    highlights = [
        highlight(1, "模型实测", 0.96, topics=[" ai ", None, "ai", ""]),
        highlight(2, "芯片功耗", 0.91),
        highlight(3, "机械臂新进展", 0.89, topics=["具身智能"]),
        highlight(4, "生物传感器", 0.85),
        highlight(5, "硬件主板拆解", 0.67),
        highlight(6, "物流改进", 0.88),
        highlight(7, "通信测试", 0.84),
        highlight(8, "材料测试", 0.98),
        highlight(9, "生物候选", 0.60),
        highlight(10, "通信未验证", 0.76, worthy=False),
    ]
    # 模型按 prompt 提供的匿名群标识返回群专用表述。
    lab_copy_key = stable_key(LAB)[:12]
    highlights[0]["group_copy"] = {lab_copy_key: "工作群用的实测表述"}
    highlights[7]["screenshot_path"] = "/untrusted/model-path.png"
    result = await radar.run(cfg, highlights)
    prompt = radar.model.call_args.args[2]
    assert all(topic in prompt for topic in ("芯片", "具身智能", "生物", "硬件主板", "物流", "通信", "保留实测指标"))
    assert all(target not in prompt for target in (LAB, TEAM, FAMILY))
    assert [item["url"] for item in result["highlights"]] == [highlights[i]["url"] for i in (7, 0, 1, 2, 5, 3, 6, 9, 4, 8)]
    assert {item["url"]: item["topics"] for item in result["highlights"]}[highlights[0]["url"]] == ["ai"]
    photos = {item["url"]: item["screenshot_path"] for item in result["highlights"]}
    assert [photos[highlights[i]["url"]] for i in (7, 8, 9)] == [None, None, None]

    sent_calls = list(radar.sender.await_args_list)
    by_target = {LAB: [], TEAM: [], FAMILY: []}
    for call in sent_calls:
        by_target[f"{call.args[0]}:{call.args[1]}"].append(call)
    assert len(sent_calls) == 8
    for target, indexes in {LAB: (0, 1), TEAM: (2, 3, 4), FAMILY: (0, 5, 6)}.items():
        calls = by_target[target]
        assert len(calls) == len(indexes)
        for call, idx in zip(calls, indexes):
            assert highlights[idx]["url"] in call.args[2]
            assert not call.args[2].lstrip().startswith("•")
            assert call.kwargs["image_paths"] == [photos[highlights[idx]["url"]]]
            assert call.kwargs["image_first"] is True
    assert "工作群用的实测表述" in by_target[LAB][0].args[2]
    assert "工作群用的实测表述" not in by_target[FAMILY][0].args[2]

    tg_texts = [call.kwargs["plain_text"] for call in radar.notifier.deliver.await_args_list]
    assert len(tg_texts) == len(highlights)
    assert all(not text.lstrip().startswith("•") for text in tg_texts)
    assert all(item["url"] in text and "工作群用的实测表述" not in text for item, text in zip(
        sorted(highlights, key=lambda h: h["score"], reverse=True), tg_texts
    ))
    sent_tg_photos = [p for call in radar.notifier.send_photos.await_args_list for p in call.kwargs["photo_paths"]]
    assert sent_tg_photos == [photo for photo in photos.values() if photo]


async def test_routes_read_topics_from_paired_place_and_control_attachments(radar, tmp_path):
    path = tmp_path / "core.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE places (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        for target, topics in ((LAB, []), (LAB.replace("wechat:", "wechat_owner:"), ["神经渲染"]),
                               (TEAM, ["硬件主板"]), (TEAM.replace("wechat:", "wechat_owner:"), ["生物"])):
            card = PlaceCard(place_key=target, title="测试群", kind="group", watch_topics=topics)
            db.execute("INSERT INTO places VALUES (?, ?)", (target, card.model_dump_json()))
    before = path.read_bytes()
    cfg = radar.config(core_db_path=str(path), capture_screenshots=True, group_routes=[
        {"target": LAB, "include_screenshots": False}, {"target": TEAM},
    ])
    result = await radar.run(cfg, [highlight(1, "神经渲染新结果", 0.9), highlight(2, "硬件主板", 0.8),
                                   highlight(3, "生物方向", 0.7)])
    lab, team = radar.sender.await_args_list
    assert "神经渲染新结果" in lab.args[2] and lab.kwargs["image_paths"] == [] and not lab.kwargs["image_first"]
    assert lab.kwargs["title"] == "神经渲染新结果" and lab.kwargs["url"] in lab.args[2]
    assert "硬件主板" in team.args[2] and "生物方向" not in team.args[2]
    assert team.kwargs["image_paths"] == [result["highlights"][1]["screenshot_path"]]
    assert team.kwargs["image_first"] is True
    assert radar.screenshot.await_count == 2
    assert path.read_bytes() == before


async def test_caps_count_confirmed_items_each_local_day_and_keep_batch_receipts(radar):
    cfg = radar.config(group_routes=[{"target": LAB, "topics": ["AI"], "max_items_per_run": 2, "daily_cap": 3}])
    groups = [[highlight(num + i, "AI 路由", 0.9 - i * 0.02) for i in range(3)] for num in (10, 20, 30, 40)]
    results = []
    for day, items in zip((AT, AT + timedelta(hours=1), AT + timedelta(hours=2), AT + timedelta(hours=12)), groups):
        results.append(await radar.run(cfg, items, at=day))
    assert radar.sender.await_count == 5
    assert radar.notifier.deliver.await_count == 12
    state = State(cfg.state_db_path)
    assert state.radar_group_count(LAB, "2026-11-24") == 3
    assert state.radar_group_count(LAB, "2026-11-25") == 2
    first_key = stable_key(sorted(item["url"] for item in groups[0]))
    assert state.radar_delivered(first_key, LAB)
    await deliver_selection(first_key, results[0], cfg, state=state, notifier=radar.notifier,
                            sender=radar.sender, owner_target=None, at=AT + timedelta(days=2))
    assert radar.sender.await_count == 5 and radar.notifier.deliver.await_count == 12


@pytest.mark.parametrize("caps", [{}, {"max_items_per_run": None, "daily_cap": None}])
async def test_uncapped_group_delivers_all_matches_in_pending_and_new_batches(radar, caps):
    cfg = radar.config(capture_screenshots=True, group_routes=[{"target": LAB, "topics": ["AI"], **caps}])
    route, = cfg.group_routes
    assert route.max_items_per_run is None and route.daily_cap is None
    groups = [[highlight(num + i, "AI 实测", 0.9 - i * 0.02) for i in range(5)] for num in (10, 20)]
    radar.sender.side_effect = [False, *(True for _ in range(10))]
    with pytest.raises(RuntimeError, match="x_radar_share_unconfirmed"):
        await radar.run(cfg, [*groups[0], highlight(19, "材料进展", 0.99)])
    await radar.run(cfg, [*groups[1], highlight(29, "AI 低分候选", 0.40)], at=AT + timedelta(hours=1))
    calls = list(radar.sender.await_args_list)
    assert len(calls) == 11
    retry_and_new = calls[1:]
    expected_urls = [item["url"] for batch in groups for item in batch]
    for call, expected_url in zip(retry_and_new, expected_urls):
        assert expected_url in call.args[2]
        assert len(call.kwargs["image_paths"]) == 1
        assert call.kwargs["image_first"] is True
    state = State(cfg.state_db_path)
    assert state.radar_group_count(LAB, "2026-11-24") == 10
    assert not state.pending_radar()
    assert radar.notifier.deliver.await_count == 12


async def test_pending_batch_retries_only_unconfirmed_targets_and_shares_run_limit(radar):
    cfg = radar.config(group_routes=[
        {"target": LAB, "max_items_per_run": 1}, {"target": TEAM, "max_items_per_run": 1},
    ])
    radar.sender.side_effect = [True, False, True, True]
    with pytest.raises(RuntimeError, match="x_radar_share_unconfirmed"):
        await radar.run(cfg, [highlight(1, "旧帖", 0.9)])
    await radar.run(cfg, [highlight(2, "新帖", 0.9)])
    sent = radar.sender.await_args_list
    assert [(call.args[1], "旧帖" in call.args[2]) for call in sent] == [
        ("fixture-lab@chatroom", True), ("small-team@chatroom", True),
        ("small-team@chatroom", True), ("fixture-lab@chatroom", False),
    ]
    assert sent[1].args[3] == sent[2].args[3]
    state = State(cfg.state_db_path)
    assert (state.radar_group_count(LAB, "2026-11-24"), state.radar_group_count(TEAM, "2026-11-24")) == (2, 1)
    assert radar.notifier.deliver.await_count == 2


async def test_retry_preserves_the_attempted_slice_after_daily_budget_resets(radar):
    cfg = radar.config(group_routes=[{"target": LAB, "daily_cap": 2}])
    await radar.run(cfg, [highlight(1, "首帖", 0.99)])
    radar.sender.side_effect = [False, True]
    with pytest.raises(RuntimeError, match="x_radar_share_unconfirmed"):
        await radar.run(cfg, [highlight(2, "第二帖", 0.90), highlight(3, "第三帖", 0.80)])
    await radar.run(cfg, [], at=AT + timedelta(days=1))
    first_try, retry = radar.sender.await_args_list[-2:]
    assert first_try == retry
    assert "第二帖" in retry.args[2] and "第三帖" not in retry.args[2]
    assert State(cfg.state_db_path).radar_group_count(LAB, "2026-11-25") == 1


async def test_core_sender_reuses_registered_images_for_same_queue_key(ctx, tmp_path):
    photo = tmp_path / "shot.png"
    photo.write_bytes(b"fake screenshot")
    send = core_sender(ctx)
    assert await send("console", "owner", "测试截图", "radar-retry", image_paths=[str(photo)])
    sent = ctx.store.sends.require("snd_proactive_radar-retry")
    assert sent.content[-1].type == "file"
    assert await send("console", "owner", "测试截图", "radar-retry", image_paths=[str(photo)])
    assert ctx.store.sends.require(sent.id).content == sent.content
    assert len(ctx.store.files.list()) == 1


async def test_legacy_targets_keep_threshold_worthiness_and_screenshots_without_topics(radar):
    cfg = radar.config(wechat_targets=[LAB, TEAM, LAB], min_score=0.8, capture_screenshots=True)
    items = [highlight(1, "高分甲", 0.91), highlight(2, "高分乙", 0.90), highlight(3, "高分丙", 0.81),
             highlight(4, "低分", 0.79), highlight(5, "不适合群发", 0.95, worthy=False)]
    for item in items:
        del item["topics"]
    result = await radar.run(cfg, items)
    assert "group_copy" not in radar.model.call_args.args[2]
    assert all(item["topics"] == [] for item in result["highlights"])
    assert radar.notifier.deliver.await_count == 5
    sent = list(radar.sender.await_args_list)
    assert len(sent) == 6
    assert [call.args[1] for call in sent] == ["fixture-lab@chatroom"] * 3 + ["small-team@chatroom"] * 3
    for place_calls in (sent[:3], sent[3:]):
        for call, expected_item in zip(place_calls, items[:3]):
            assert expected_item["url"] in call.args[2]
            assert Path(call.kwargs["image_paths"][0]).parent.name == "shots"
            assert call.kwargs["image_first"] is True


async def test_ascii_short_topic_requires_word_boundary(radar):
    cfg = radar.config(group_routes=[{"target": LAB, "topics": ["AI"], "max_items_per_run": 4}])
    items = [
        highlight(1, "Container toolchain email maintenance", 0.95),
        highlight(2, "New AI-powered chip", 0.90),
    ]
    await radar.run(cfg, items)
    assert radar.sender.await_count == 1
    sent_text = radar.sender.await_args.args[2]
    assert items[0]["url"] not in sent_text
    assert items[1]["url"] in sent_text


async def test_dry_run_and_independent_text_photo_queue_retries(radar):
    cfg = radar.config(capture_screenshots=True, drip_delivery=True, wechat_targets=[LAB])
    items = [highlight(24, "芯片测试", .99)]
    await radar.run(cfg, items, dry_run=True)
    radar.screenshot.assert_not_awaited()
    assert not Path(cfg.state_db_path).exists()

    radar.notifier.deliver.side_effect = [DeliveryResult(False, True), DeliveryResult(True, True)]
    radar.notifier.send_photos.side_effect = [0, 1]
    with pytest.raises(RuntimeError, match="telegram_unconfirmed"):
        await radar.run(cfg, items)
    state = State(cfg.state_db_path)
    assert len(state.list_radar_share_queue(target=LAB)) == 1
    radar.notifier.send_photos.assert_not_awaited()
    assert (await radar.run(cfg, []))["failures"]
    await radar.run(cfg, [])
    assert not state.pending_radar()
    assert radar.notifier.deliver.await_count == 2 and radar.notifier.send_photos.await_count == 2
    assert len(state.list_radar_share_queue(target=LAB)) == 1


async def test_archive_only_skips_photos_and_finishes_batch(radar):
    cfg = radar.config(capture_screenshots=True)
    radar.notifier.deliver.return_value = DeliveryResult(False, True, tg_required=False)
    await radar.run(cfg, [highlight(24, "芯片测试", .99)])
    radar.notifier.deliver.assert_awaited_once()
    radar.screenshot.assert_awaited_once()
    radar.notifier.send_photos.assert_not_awaited()
    assert not State(cfg.state_db_path).pending_radar()
