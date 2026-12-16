from unittest.mock import AsyncMock
import pytest
from hypo_agent.schema import Event, Place, PlaceCard, Sender, Content, AgentError, new_id
from .helpers import accept, mock_effects, pump


def batch_for(ctx, signal, bound, *, finish=True):
    key = "sim_wechat_owner:unjudged-place"
    kind = "direct" if signal == "direct" else "group"
    ctx.store.places.put(PlaceCard(place_key=key, title="测试场所", kind=kind, audience_level=0,
                                  speak_policy="authorized"))
    node = ctx.store.nodes.require("nd_00000000000000000000000002")
    if bound and key not in node.places:
        node.places.append(key)
        ctx.store.nodes.put(node)
    event = Event(id=new_id("evt"), bat_id="pending", kind="message", dedup_key=new_id("evt"),
        occurred_at=ctx.now(), received_at=ctx.now(), channel_id="sim_wechat_owner",
        seen_from="owner", from_self=False, place=Place(id="unjudged-place", kind=kind, title="测试场所"),
        sender=Sender(account="teacher-wx", display_name="老师"),
        content=[Content(type="text", text="帮我查一下 GPU 进展")],
        mentions_assistant=signal == "assistant", mentions_owner=signal == "owner")
    batch = ctx.switchboard.assign(event)
    event.bat_id = batch.id
    with ctx.store.transaction():
        ctx.store.events.put(event)
        ctx.store.batches.put(batch)
    if finish and batch.status == "open":
        ctx.switchboard.close(batch, "window")
    return ctx.store.batches.require(batch.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("signal", ["direct", "assistant", "owner"])
@pytest.mark.parametrize("bound", [False, True])
async def test_priority_inputs_route_without_judgement_and_never_rejudge(ctx, signal, bound):
    mock_effects(ctx)
    ctx.config.current.runtime.retries = 0
    ctx.judge.set_available(False)
    original = ctx.judge.judge_many
    ctx.judge.judge_many = AsyncMock(side_effect=original)
    batch = await pump(ctx, batch_for(ctx, signal, bound))
    assert batch.status == "routed"
    assert batch.tags.route.action == ("direct" if bound else "director")
    assert batch.tags.matter.category == "unknown"
    assert (batch.tags.matter.about_owner, batch.tags.matter.needs_action, batch.tags.matter.urgent) == (0, 0, 0)
    assert "判断器不可用，未经判断，先交给" in batch.tags.route.reason
    assert all(n.by == "binding" for n in batch.tags.owner_node)
    assert not ctx.gate.submit.called
    rows = ctx.store.journal.list(trace_id=batch.id)
    route = next(j for j in rows if j.module == "B4" and j.action == "route")
    assert "未经判断" in route.summary and route.confidence is None
    before = ctx.judge.judge_many.await_count
    ctx.judge.set_available(True)
    await pump(ctx, batch)
    assert ctx.judge.judge_many.await_count == before


@pytest.mark.asyncio
async def test_ordinary_group_still_waits_and_recovers(ctx):
    mock_effects(ctx)
    ctx.config.current.runtime.retries = 0
    ctx.judge.set_available(False)
    batch = await pump(ctx, batch_for(ctx, "ordinary", True))
    assert batch.status == "waiting_judge" and batch.tags.route.action == "hold"
    assert not ctx.runtime.deliver.called
    ctx.judge.set_available(True)
    assert (await pump(ctx, batch)).status == "routed"


@pytest.mark.asyncio
async def test_mentions_owner_anywhere_in_batch_triggers_fallback(ctx):
    mock_effects(ctx)
    ctx.config.current.runtime.retries = 0
    ctx.judge.set_available(False)
    first = batch_for(ctx, "owner", False, finish=False)
    last = batch_for(ctx, "ordinary", False)
    assert first.id == last.id and len(last.event_ids) == 2
    assert (await pump(ctx, last)).status == "routed"


@pytest.mark.asyncio
@pytest.mark.parametrize("signal", ["assistant", "owner"])
async def test_priority_message_is_not_held_behind_ordinary_same_place(ctx, signal):
    mock_effects(ctx)
    ctx.config.current.runtime.retries = 0
    ctx.judge.set_available(False)
    held = await pump(ctx, batch_for(ctx, "ordinary", False))
    priority = await pump(ctx, batch_for(ctx, signal, False))
    assert held.status == "waiting_judge" and priority.status == "routed"
    assert ctx.store.batches.require(held.id).status == "waiting_judge"


@pytest.mark.asyncio
async def test_ownership_unavailable_also_discards_matter_judgement(ctx):
    mock_effects(ctx)
    ctx.judge.judge = AsyncMock(side_effect=AgentError("unavailable", "归属判断离线", True))
    batch = await pump(ctx, batch_for(ctx, "direct", False))
    assert batch.status == "routed" and batch.tags.matter.category == "unknown"
    assert batch.tags.route.action == "director" and "未经判断" in batch.tags.route.reason
    assert not ctx.gate.submit.called


@pytest.mark.asyncio
async def test_delivery_retry_does_not_rejudge_unjudged_batch(ctx):
    mock_effects(ctx)
    ctx.config.current.runtime.retry_interval_s = 0
    ctx.judge.set_available(False)
    ctx.judge.judge_many = AsyncMock(side_effect=ctx.judge.judge_many)
    attempts = 0
    calls_at_first_deliver = None
    async def deliver(item):
        nonlocal attempts, calls_at_first_deliver
        attempts += 1
        if attempts == 1:
            calls_at_first_deliver = ctx.judge.judge_many.await_count
            raise AgentError("unavailable", "派送队列暂不可用", True)
        return item
    ctx.runtime.deliver = AsyncMock(side_effect=deliver)
    batch = await pump(ctx, batch_for(ctx, "assistant", True))
    assert batch.status == "routed" and batch.attempts == 1
    assert calls_at_first_deliver == 1 + ctx.config.current.runtime.retries
    assert ctx.judge.judge_many.await_count == calls_at_first_deliver and attempts == 2
    assert batch.tags.matter.category == "unknown"


@pytest.mark.asyncio
async def test_transient_judge_failure_retries_before_unjudged_fallback(ctx):
    mock_effects(ctx)
    ctx.config.current.runtime.retries = 2
    ctx.config.current.runtime.retry_interval_s = 0
    real_judge_many = ctx.judge.judge_many
    calls = 0

    async def flaky_judge_many(ids, inputs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise AgentError("unavailable", "判断器瞬时波动", True)
        return await real_judge_many(ids, inputs)

    ctx.judge.judge_many = flaky_judge_many
    batch = await pump(ctx, batch_for(ctx, "direct", True))
    assert calls == 2
    assert batch.status in ("done", "routed")
    assert batch.tags.matter.category != "unknown"
    assert "未经判断" not in batch.tags.route.reason


@pytest.mark.asyncio
async def test_unjudged_owner_direct_false_holds_owner_dm_in_waiting_judge(ctx):
    mock_effects(ctx)
    ctx.config.current.runtime.retries = 1
    ctx.config.current.runtime.retry_interval_s = 0
    ctx.config.current.routing.unjudged_owner_direct = False
    ctx.judge.set_available(False)
    owner_dm = await pump(ctx, batch_for(ctx, "direct", True))
    assert owner_dm.status == "waiting_judge"
    assert owner_dm.tags.route.action == "hold"
    assert not ctx.runtime.deliver.called

    # 提到助手在重试耗尽后仍走降级直达；小号私聊也仍走降级。
    mentioned = await pump(ctx, batch_for(ctx, "assistant", True))
    assert mentioned.status == "routed" and "未经判断" in mentioned.tags.route.reason

    event = Event(id=new_id("evt"), bat_id="pending", kind="message", dedup_key=new_id("evt"),
        occurred_at=ctx.now(), received_at=ctx.now(), channel_id="sim_wechat",
        seen_from="assistant", from_self=False, place=Place(id="asst-direct", kind="direct", title="小号私聊"),
        sender=Sender(account="teacher-wx", display_name="老师"),
        content=[Content(type="text", text="查一下进度")])
    asst_batch = ctx.switchboard.assign(event)
    event.bat_id = asst_batch.id
    with ctx.store.transaction():
        ctx.store.events.put(event)
        ctx.store.batches.put(asst_batch)
    ctx.switchboard.close(asst_batch, "window")
    asst_dm = await pump(ctx, ctx.store.batches.require(asst_batch.id))
    assert asst_dm.status == "routed" and "未经判断" in asst_dm.tags.route.reason


@pytest.mark.asyncio
@pytest.mark.parametrize(("channel", "account", "from_owner"), [
    ("sim_qq", "owner-qq", True), ("sim_qq", "junior-qq", False),
    ("sim_wechat", "owner-wx", True), ("sim_tg", "owner-tg", True),
])
async def test_assistant_dm_bypasses_real_judge_cooldown(ctx, channel, account, from_owner):
    mock_effects(ctx)
    ctx.config.current.judges.implementation = "decisions"
    ctx.config.current.runtime.retries = 2
    ctx.config.current.runtime.retry_interval_s = 60
    ctx.config.current.routing.unjudged_owner_direct = False
    ctx.judge.decisions.judge_many = AsyncMock(side_effect=AgentError("unavailable", "模拟离线", True))
    with pytest.raises(AgentError, match="模拟离线"):
        await ctx.judge.judge("matter", {})
    batch = await pump(ctx, await accept(ctx, channel=channel, account=account, place="assistant-dm", kind="direct"))
    assert batch.status == "routed"
    assert batch.tags.from_owner is from_owner
    assert batch.tags.to_assistant
    assert ctx.judge.decisions.judge_many.await_count == 1
    assert ctx.runtime.deliver.await_count == 1


@pytest.mark.asyncio
async def test_all_judges_down_bypasses_owner_private_places_even_without_mention(ctx, monkeypatch):
    from hypo_agent.config.models import JudgeRouteConfig
    from hypo_agent.schema import RawEvent

    mock_effects(ctx)
    ctx.config.current.judges.implementation = "decisions"
    ctx.config.current.judges.endpoint = "https://api.openai.com/v1/decisions"
    ctx.config.current.judges.model = "gpt-6-luna"
    ctx.config.current.judges.api_key_env = "OPENAI_API_KEY"
    ctx.config.current.judges.fallbacks = [
        JudgeRouteConfig(
            name="example-relay-deepseek",
            implementation="openai_chat",
            endpoint="https://api.example.test/v1/chat/completions",
            model="deepseek-v4.1-flash",
            api_key_env="EXAMPLE_RELAY_TEST_KEY",
            direct=True,
        )
    ]
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("EXAMPLE_RELAY_TEST_KEY", "test-fb-key")
    ctx.config.current.routing.unjudged_owner_direct = False
    ctx.config.current.gate.owner_private_places.extend([
        "sim_wechat:solo-group",
        "sim_wechat_owner:solo-self",
        "sim_wechat_owner:filehelper",
    ])
    ctx.store.places.put(PlaceCard(place_key="sim_wechat:solo-group", title="一人备忘群", kind="group"))
    ctx.store.places.put(PlaceCard(place_key="sim_wechat_owner:solo-self", title="本人小群", kind="group"))
    ctx.store.places.put(PlaceCard(place_key="sim_wechat_owner:filehelper", title="文件传输助手", kind="direct"))

    await ctx.http.aclose()
    ctx.http = __import__("httpx").AsyncClient(
        transport=__import__("httpx").MockTransport(lambda _req: __import__("httpx").Response(503))
    )

    # 1) console:owner + owner_private_places without @assistant all bypass straight to director.
    console_batch = await pump(ctx, await accept(
        ctx, channel="console", account="owner", place="owner", kind="direct", text="在吗，查一下状态",
    ))
    assert console_batch.status == "routed"
    assert console_batch.tags.route.action == "director"
    assert ctx.judge.available is False

    solo_batch = await pump(ctx, await accept(
        ctx, channel="sim_wechat", account="owner-wx", place="solo-group", kind="group", text="帮我记一条笔记",
    ))
    assert solo_batch.status == "routed"
    assert solo_batch.tags.route.action == "director"
    assert solo_batch.tags.route.reason == "判断器全部不可用，本人私聊直通主任"

    raw_fh = RawEvent(
        dedup_key=f"sim_wechat_owner:{new_id('evt')}",
        occurred_at=ctx.now(),
        seen_from="owner",
        from_self=True,
        place=Place(id="filehelper", kind="direct", title="文件传输助手"),
        sender=Sender(account="owner-wx", display_name="本人"),
        content=[Content(type="text", text="测试文件传输助手直通")],
    )
    evt_fh = (await ctx.inbox.accept("sim_wechat_owner", [raw_fh]))[0]
    fh_batch = ctx.store.batches.require(evt_fh.bat_id)
    ctx.switchboard.close(fh_batch, "window")
    fh_routed = await pump(ctx, fh_batch)
    assert fh_routed.status == "routed"
    assert fh_routed.tags.route.action == "director"
    assert fh_routed.tags.route.reason == "判断器全部不可用，本人私聊直通主任"

    # 2) Friend DM on seen_from="owner" (not in owner_private_places) still holds when unjudged_owner_direct=False.
    friend_dm = await pump(ctx, batch_for(ctx, "direct", True))
    assert friend_dm.status == "waiting_judge"

    # 3) Ordinary group still holds, and an owner message in owner_private_places behind a held batch still bypasses.
    held = await pump(ctx, await accept(
        ctx, channel="sim_qq", account="junior-qq", place="ordinary-group", kind="group", text="今天中午吃啥",
    ))
    assert held.status == "waiting_judge"

    held_same_place = await pump(ctx, await accept(
        ctx, channel="sim_wechat", account="junior-wx", place="solo-group", kind="group", text="有人在吗",
    ))
    assert held_same_place.status == "waiting_judge"
    owner_behind_held = await pump(ctx, await accept(
        ctx, channel="sim_wechat", account="owner-wx", place="solo-group", kind="group", text="我在，继续处理",
    ))
    assert owner_behind_held.status == "routed"
    assert owner_behind_held.tags.route.action == "director"
    assert owner_behind_held.tags.route.reason == "判断器全部不可用，本人私聊直通主任"


@pytest.mark.asyncio
async def test_healthy_judge_still_runs_for_owner_private_places(ctx, monkeypatch):
    mock_effects(ctx)
    ctx.config.current.judges.implementation = "decisions"
    ctx.config.current.judges.endpoint = "https://api.openai.com/v1/decisions"
    ctx.config.current.judges.model = "gpt-6-luna"
    ctx.config.current.judges.api_key_env = "OPENAI_API_KEY"
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    ctx.config.current.gate.owner_private_places.append("sim_wechat:solo-healthy")
    ctx.store.places.put(PlaceCard(place_key="sim_wechat:solo-healthy", title="健康测试群", kind="group"))

    from hypo_agent.fakes import FakeJudge
    fake = FakeJudge("fixtures/judge.yaml")
    calls = 0

    async def ok_decide(ids, inputs, cfg):
        nonlocal calls
        calls += 1
        return await fake.judge_many(ids, {**inputs, "_options": {
            id: cfg.questions[id].options for id in ids if id in cfg.questions and cfg.questions[id].options
        }})

    ctx.judge.decisions.judge_many = ok_decide
    batch = await pump(ctx, await accept(
        ctx, channel="sim_wechat", account="owner-wx", place="solo-healthy", kind="group", text="哈哈",
    ))
    assert calls >= 1
    assert batch.status in ("done", "routed")
    assert batch.tags.route.reason != "判断器全部不可用，本人私聊直通主任"


@pytest.mark.asyncio
async def test_owner_private_half_open_recovery_and_400_not_marked_all_down_and_mixed_batch_immediate(ctx, monkeypatch):
    from hypo_agent.fakes import FakeJudge
    from hypo_agent.schema import RawEvent

    mock_effects(ctx)
    ctx.config.current.judges.implementation = "decisions"
    ctx.config.current.judges.endpoint = "https://api.openai.com/v1/decisions"
    ctx.config.current.judges.model = "gpt-6-luna"
    ctx.config.current.judges.api_key_env = "OPENAI_API_KEY"
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    ctx.config.current.routing.unjudged_owner_direct = False
    ctx.config.current.gate.owner_private_places.append("sim_wechat:solo-recover")
    ctx.store.places.put(PlaceCard(place_key="sim_wechat:solo-recover", title="恢复测试群", kind="group"))

    judge_mode = "down"
    fake = FakeJudge("fixtures/judge.yaml")
    calls = 0

    async def decide(ids, inputs, cfg):
        nonlocal calls
        calls += 1
        if judge_mode == "down":
            raise AgentError("unavailable", "down", True)
        if judge_mode == "bad_request":
            raise AgentError("invalid_request", "HTTP 400", False)
        return await fake.judge_many(ids, {**inputs, "_options": {
            id: cfg.questions[id].options for id in ids if id in cfg.questions and cfg.questions[id].options
        }})

    ctx.judge.decisions.judge_many = decide

    # 1) Mixed batch [owner, non-owner] still has Switchboard._immediate == True when Judge is down.
    b_fail = await pump(ctx, await accept(
        ctx, channel="sim_wechat", account="owner-wx", place="solo-recover", kind="group", text="先触发一次离线",
    ))
    assert b_fail.status == "routed" and ctx.judge.available is False

    # During cooldown, next owner message bypasses without calling Judge again.
    before_calls = calls
    b_cooling = await pump(ctx, await accept(
        ctx, channel="sim_wechat", account="owner-wx", place="solo-recover", kind="group", text="冷却中直通",
    ))
    assert b_cooling.status == "routed" and calls == before_calls

    # 2) After cooldown expires, incoming owner message probes recovery and flips available=True!
    judge_mode = "up"
    ctx.clock_offset_s += 6
    b_recover = await pump(ctx, await accept(
        ctx, channel="sim_wechat", account="owner-wx", place="solo-recover", kind="group", text="主路恢复了吗",
    ))
    assert calls > before_calls
    assert ctx.judge.available is True
    assert b_recover.tags.route.reason != "判断器全部不可用，本人私聊直通主任"

    # 3) HTTP 400 invalid_request while Judge is healthy must NOT be stamped as "判断器全部不可用".
    ctx.config.current.runtime.retries = 0
    judge_mode = "bad_request"
    b_400 = await pump(ctx, await accept(
        ctx, channel="sim_wechat", account="owner-wx", place="solo-recover", kind="group", text="400测试",
    ))
    assert ctx.judge.available is True
    assert b_400.status == "failed"

    # 4) Mixed batch [owner, other] behind held batch has _immediate == True.
    ctx.judge.circuits.clear()
    ctx.judge._available = True
    judge_mode = "down"
    held = await pump(ctx, await accept(
        ctx, channel="sim_wechat", account="junior-wx", place="solo-recover", kind="group", text="队头占坑",
    ))
    assert held.status == "waiting_judge"
    raw1 = RawEvent(
        dedup_key=f"sim_wechat:{new_id('evt')}", occurred_at=ctx.now(), seen_from="assistant", from_self=False,
        place=Place(id="solo-recover", kind="group", title="恢复测试群"),
        sender=Sender(account="owner-wx", display_name="本人"),
        content=[Content(type="text", text="主人消息")],
    )
    raw2 = RawEvent(
        dedup_key=f"sim_wechat:{new_id('evt')}", occurred_at=ctx.now(), seen_from="assistant", from_self=False,
        place=Place(id="solo-recover", kind="group", title="恢复测试群"),
        sender=Sender(account="junior-wx", display_name="同学"),
        content=[Content(type="text", text="随后插一句")],
    )
    ev1 = (await ctx.inbox.accept("sim_wechat", [raw1]))[0]
    ev2 = (await ctx.inbox.accept("sim_wechat", [raw2]))[0]
    assert ev1.bat_id == ev2.bat_id
    mixed = ctx.store.batches.require(ev2.bat_id)
    ctx.switchboard.close(mixed, "window")
    assert ctx.switchboard.immediate(mixed) is True
    mixed_routed = await pump(ctx, mixed)
    assert mixed_routed.status == "routed"
    assert mixed_routed.tags.route.reason == "判断器全部不可用，本人私聊直通主任"


