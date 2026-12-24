"""Unit tests for routing.channel_failover (tiered inbound standby)."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError

from hypo_agent.config.models import Channel, ChannelFailoverRule, RoutingConfig
from hypo_agent.schema import Content, Place, RawEvent, Sender, new_id
from hypo_agent.switchboard.failover import FAILOVER_ATTENTION, ChannelFailover
from hypo_agent.switchboard.tests.helpers import mock_effects, pump

SHARED_GROUP = "27BA04EE000000000000000000000001"
OTHER_GROUP = "89BBA0A9000000000000000000000002"
OWNER_DM = "2FD2B920000000000000000000000003"


def _setup_qq_channels(ctx, *, adapter_kind=None, rule_kwargs=None):
    channels = ctx.config.current.channels.channels
    if not any(c.id == "qq" for c in channels):
        channels.append(Channel(
            id="qq",
            kind="simulated",
            title="QQ小号",
            endpoint="http://127.0.0.1:19101/qq",
            token="tok-qq",
            seen_from="assistant",
            self_account="10001",
            enabled=True,
            adapter_kind=adapter_kind,
        ))
    if not any(c.id == "qqbot" for c in channels):
        channels.append(Channel(
            id="qqbot",
            kind="simulated",
            title="QQ官方机器人",
            endpoint="http://127.0.0.1:19102/qqbot",
            token="tok-qqbot",
            seen_from="assistant",
            self_account="20002",
            enabled=True,
        ))
    defaults = {
        "name": "qq-assistant",
        "primary_channel": "qq",
        "secondary_channel": "qqbot",
        "shared_places": [f"qqbot:{SHARED_GROUP}"],
        "probe_interval_s": 30.0,
        "unhealthy_after_s": 60.0,
        "recover_after_s": 30.0,
        "notify_owner": True,
    }
    if rule_kwargs:
        defaults.update(rule_kwargs)
    rule = ChannelFailoverRule(**defaults)
    ctx.config.current.routing.channel_failover = [rule]
    ctx.config.version += 1
    return rule


async def _accept_on(ctx, *, channel, place, kind="group", text="你好助手", mention=True, account="peer-1"):
    raw = RawEvent(
        dedup_key=f"{channel}:{new_id('evt')}",
        occurred_at=ctx.now(),
        seen_from="assistant",
        from_self=False,
        place=Place(id=place, kind=kind, title="测试会话"),
        sender=Sender(account=account, display_name="群友"),
        content=[Content(type="text", text=text)],
        mentions_assistant=mention,
    )
    event = (await ctx.inbox.accept(channel, [raw]))[0]
    batch = ctx.store.batches.require(event.bat_id)
    if batch.status == "open":
        ctx.switchboard.close(batch, "window")
    return ctx.store.batches.require(batch.id)


def _install_health_client(ctx, handler):
    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport)
    ctx.http = client
    ctx.loopback_http = client
    return client


def _failover_journal_entries(ctx):
    return [
        entry for entry in ctx.store.journal.list(limit=200)
        if entry.detail.get("failover_rule") == "qq-assistant"
    ]


def test_channel_failover_rule_validation():
    with pytest.raises(ValidationError):
        ChannelFailoverRule(
            name="bad",
            primary_channel="qq",
            secondary_channel="qq",
            shared_places=["qq:g1"],
        )
    with pytest.raises(ValidationError):
        RoutingConfig(channel_failover=[
            ChannelFailoverRule(name="dup", primary_channel="qq", secondary_channel="qqbot"),
            ChannelFailoverRule(name="dup", primary_channel="qq2", secondary_channel="qqbot"),
        ])


@pytest.mark.asyncio
async def test_no_failover_rules_leaves_behavior_unchanged_and_no_bg_task(ctx):
    mock_effects(ctx)
    _setup_qq_channels(ctx)
    ctx.config.current.routing.channel_failover = []
    ctx.config.version += 1
    probed = []

    def handler(request):
        probed.append(str(request.url))
        return httpx.Response(200, json={"ok": True})

    client = _install_health_client(ctx, handler)
    try:
        await ctx.switchboard.start()
        assert not ctx.switchboard.failover.background_running()
        batch = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="在吗")
        result = await pump(ctx, batch)
        assert not probed
        assert result.tags.route.action != "record_only"
        assert ctx.runtime.deliver.call_count == 1
        ctx.gate.notify_owner.assert_not_called()
    finally:
        await ctx.switchboard.stop()
        await client.aclose()


@pytest.mark.asyncio
async def test_always_prefers_health_detail_with_fallback_and_handles_legacy_and_channel_v1(ctx):
    mock_effects(ctx)
    # No adapter_kind set at all!
    _setup_qq_channels(ctx, adapter_kind=None, rule_kwargs={"probe_interval_s": 5.0})
    requested = []
    response_mode = {"kind": "legacy_offline"}

    def handler(request):
        requested.append((request.url.path, request.headers.get("authorization")))
        if response_mode["kind"] == "fallback":
            if request.url.path.endswith("/v1/health/detail"):
                return httpx.Response(404, json={"detail": "not found"})
            return httpx.Response(200, json={"ok": True})
        if response_mode["kind"] == "legacy_offline":
            return httpx.Response(200, json={
                "ok": True, "collection_state": "live", "node_connection": "offline",
            })
        if response_mode["kind"] == "channel_v1_breaker":
            return httpx.Response(200, json={"ok": True, "status": "circuit_open"})
        if response_mode["kind"] == "channel_v1_unknown":
            # adapters/channel returns ok=True when account failed to load (status='unknown').
            return httpx.Response(200, json={"ok": True, "status": "unknown"})
        return httpx.Response(200, json={"ok": True, "status": "live"})

    client = _install_health_client(ctx, handler)
    try:
        # 1) Legacy QQ node_connection='offline' even when ok=True triggers failover.
        b0 = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="离线1")
        assert (await pump(ctx, b0)).tags.route.action != "record_only"
        assert requested == [("/qq/v1/health/detail", "Bearer tok-qq")]
        assert ctx.switchboard.failover.state_for("qq-assistant") == "failover_active"

        # 2) Unlabeled channel_v1 returning circuit_open stays in failover.
        ctx.clock_offset_s += 10
        response_mode["kind"] = "channel_v1_breaker"
        b1 = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="熔断")
        assert (await pump(ctx, b1)).tags.route.action != "record_only"

        # 3) status='unknown' is NEVER treated as healthy.
        ctx.clock_offset_s += 10
        response_mode["kind"] = "channel_v1_unknown"
        b2 = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="未知状态")
        assert (await pump(ctx, b2)).tags.route.action != "record_only"
        assert ctx.switchboard.failover.state_for("qq-assistant") == "failover_active"

        # 4) Fallback to /v1/health when /v1/health/detail returns 404.
        requested.clear()
        ctx.clock_offset_s += 10
        response_mode["kind"] = "fallback"
        b3 = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="回退探测0")
        await pump(ctx, b3)
        assert requested == [
            ("/qq/v1/health/detail", "Bearer tok-qq"),
            ("/qq/v1/health", "Bearer tok-qq"),
        ]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_primary_healthy_suppresses_shared_group_only_and_normalizes_group_prefix(ctx):
    mock_effects(ctx)
    # Configure with optional 'group:' prefix and also mistakenly include OWNER_DM!
    _setup_qq_channels(ctx, rule_kwargs={
        "shared_places": [f"qqbot:group:{SHARED_GROUP}", f"qqbot:{OWNER_DM}"],
    })
    seen_requests = []

    def handler(request):
        seen_requests.append((str(request.url), request.headers.get("authorization")))
        return httpx.Response(200, json={"ok": True, "status": "live"})

    client = _install_health_client(ctx, handler)
    original_judge_many = ctx.judge.judge_many
    judge_mock = AsyncMock(side_effect=AssertionError("judge should not run for suppressed batch"))
    ctx.judge.judge_many = judge_mock
    try:
        # Incoming bare qqbot:<id> group matches configured qqbot:group:<id>.
        shared_batch = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="帮我查下")
        shared_done = await pump(ctx, shared_batch)
        assert shared_done.status == "done"
        assert shared_done.tags.route.action == "record_only"
        assert judge_mock.call_count == 0
        assert ctx.runtime.deliver.call_count == 0
        suppressed_logs = [
            entry for entry in ctx.store.journal.list(trace_id=shared_done.id, limit=50)
            if entry.detail.get("attention") == FAILOVER_ATTENTION
        ]
        assert len(suppressed_logs) == 1
        assert seen_requests == [("http://127.0.0.1:19101/qq/v1/health/detail", "Bearer tok-qq")]

        # Probe cache prevents re-probing on the very next message.
        second_shared = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="再来一条")
        second_done = await pump(ctx, second_shared)
        assert second_done.tags.route.action == "record_only"
        assert len(seen_requests) == 1

        ctx.judge.judge_many = original_judge_many

        # Unlisted group on secondary channel is never suppressed.
        other_batch = await _accept_on(ctx, channel="qqbot", place=OTHER_GROUP, text="独有群提问")
        other_done = await pump(ctx, other_batch)
        assert other_done.tags.route.action != "record_only"
        assert ctx.runtime.deliver.call_count == 1

        # Direct message MUST NEVER be suppressed even if mistakenly listed in shared_places.
        dm_batch = await _accept_on(ctx, channel="qqbot", place=OWNER_DM, kind="direct", text="私聊测试")
        dm_done = await pump(ctx, dm_batch)
        assert dm_done.tags.route.action != "record_only"
        assert ctx.runtime.deliver.call_count == 2
        ctx.gate.notify_owner.assert_not_called()
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_startup_offline_and_unknown_enter_failover_immediately_and_notify_once(ctx):
    mock_effects(ctx)
    _setup_qq_channels(ctx)

    def handler(request):
        return httpx.Response(200, json={"ok": True, "status": "unknown"})

    client = _install_health_client(ctx, handler)
    try:
        batch1 = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="启动窗口消息1")
        done1 = await pump(ctx, batch1)
        assert done1.tags.route.action != "record_only"
        assert ctx.runtime.deliver.call_count == 1
        assert ctx.switchboard.failover.state_for("qq-assistant") == "failover_active"
        assert ctx.gate.notify_owner.call_count == 1
        assert ctx.gate.notify_owner.call_args.args[0] == "info"

        # Repeated unhealthy checks do not spam owner notifications.
        ctx.clock_offset_s += 35
        batch2 = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="启动窗口消息2")
        done2 = await pump(ctx, batch2)
        assert done2.tags.route.action != "record_only"
        assert ctx.runtime.deliver.call_count == 2
        assert ctx.gate.notify_owner.call_count == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_debounce_jitter_immunity_and_recovery(ctx):
    mock_effects(ctx)
    _setup_qq_channels(ctx, rule_kwargs={
        "probe_interval_s": 10.0,
        "unhealthy_after_s": 60.0,
        "recover_after_s": 30.0,
    })
    health_state = {"mode": "ok"}

    def handler(request):
        mode = health_state["mode"]
        if mode == "ok":
            return httpx.Response(200, json={"ok": True, "status": "live"})
        if mode == "error":
            return httpx.Response(503, json={"code": "unavailable"})
        if mode == "timeout":
            raise httpx.ReadTimeout("timed out")
        return httpx.Response(200, json={"ok": False})

    client = _install_health_client(ctx, handler)
    try:
        b0 = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="初始")
        assert (await pump(ctx, b0)).tags.route.action == "record_only"
        assert ctx.switchboard.failover.state_for("qq-assistant") == "primary_active"

        ctx.clock_offset_s += 15
        health_state["mode"] = "timeout"
        b1 = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="抖动1")
        assert (await pump(ctx, b1)).tags.route.action == "record_only"
        ctx.gate.notify_owner.assert_not_called()

        ctx.clock_offset_s += 15
        health_state["mode"] = "ok"
        b2 = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="恢复抖动")
        assert (await pump(ctx, b2)).tags.route.action == "record_only"

        ctx.clock_offset_s += 15
        health_state["mode"] = "error"
        b3 = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="失败开始")
        assert (await pump(ctx, b3)).tags.route.action == "record_only"
        ctx.clock_offset_s += 50
        b4 = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="持续50秒")
        assert (await pump(ctx, b4)).tags.route.action == "record_only"
        assert ctx.switchboard.failover.state_for("qq-assistant") == "primary_active"

        ctx.clock_offset_s += 15
        b5 = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="持续65秒接管")
        assert (await pump(ctx, b5)).tags.route.action != "record_only"
        assert ctx.switchboard.failover.state_for("qq-assistant") == "failover_active"
        assert ctx.gate.notify_owner.call_count == 1

        ctx.clock_offset_s += 15
        health_state["mode"] = "ok"
        b6 = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="短暂恢复")
        assert (await pump(ctx, b6)).tags.route.action != "record_only"

        ctx.clock_offset_s += 15
        health_state["mode"] = "ok_false"
        b7 = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="再次失败")
        assert (await pump(ctx, b7)).tags.route.action != "record_only"

        ctx.clock_offset_s += 15
        health_state["mode"] = "ok"
        b8 = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="稳定恢复0")
        assert (await pump(ctx, b8)).tags.route.action != "record_only"

        ctx.clock_offset_s += 20
        b9 = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="稳定恢复20")
        assert (await pump(ctx, b9)).tags.route.action != "record_only"

        ctx.clock_offset_s += 15
        b10 = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="稳定恢复35")
        assert (await pump(ctx, b10)).tags.route.action == "record_only"
        assert ctx.switchboard.failover.state_for("qq-assistant") == "primary_active"
        assert ctx.gate.notify_owner.call_count == 2

        transitions = [(e.detail["from_state"], e.detail["to_state"]) for e in _failover_journal_entries(ctx)]
        assert transitions == [
            ("unknown", "primary_active"),
            ("primary_active", "failover_active"),
            ("failover_active", "primary_active"),
        ]
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {"ok": True, "status": "circuit_open"},
    {"ok": False, "code": "kick_breaker"},
    {"ok": True, "circuit_open": True},
    {"ok": True, "status": "offline"},
    {"ok": True, "status": "error"},
    {"ok": True, "status": "auth_required"},
])
async def test_explicit_breaker_or_offline_status_fails_over_immediately(ctx, payload):
    mock_effects(ctx)
    _setup_qq_channels(ctx, rule_kwargs={"probe_interval_s": 5.0, "unhealthy_after_s": 60.0})
    state = {"body": {"ok": True, "status": "live"}}

    def handler(request):
        return httpx.Response(200, json=state["body"])

    client = _install_health_client(ctx, handler)
    try:
        b0 = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="先健康")
        assert (await pump(ctx, b0)).tags.route.action == "record_only"
        assert ctx.switchboard.failover.state_for("qq-assistant") == "primary_active"

        ctx.clock_offset_s += 10
        state["body"] = payload
        b1 = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="立刻接管")
        assert (await pump(ctx, b1)).tags.route.action != "record_only"
        assert ctx.switchboard.failover.state_for("qq-assistant") == "failover_active"
        assert ctx.gate.notify_owner.call_count == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_ordinary_send_failure_from_unknown_cold_state_does_not_trip_failover(ctx):
    mock_effects(ctx)
    _setup_qq_channels(ctx, rule_kwargs={"probe_interval_s": 60.0, "unhealthy_after_s": 60.0})
    probes = 0

    def handler(request):
        nonlocal probes
        probes += 1
        return httpx.Response(200, json={"ok": True, "status": "live"})

    client = _install_health_client(ctx, handler)
    try:
        # Cold state (unknown): ordinary 'unavailable' send error ONLY triggers a real health probe.
        assert ctx.switchboard.failover.state_for("qq-assistant") is None
        ctx.switchboard.report_primary_failure("qq", "unavailable", detail="conn reset")
        await asyncio.sleep(0.05)
        assert probes == 1
        assert ctx.switchboard.failover.state_for("qq-assistant") == "primary_active"
        ctx.gate.notify_owner.assert_not_called()

        # Repeated ordinary send failure while primary is healthy never bypasses debounce.
        ctx.switchboard.report_primary_failure("qq", "unavailable", detail="transient")
        await asyncio.sleep(0.05)
        assert probes == 2
        assert ctx.switchboard.failover.state_for("qq-assistant") == "primary_active"
        ctx.gate.notify_owner.assert_not_called()

        # Explicit circuit_open breaker immediately fails over and keeps cache.
        ctx.switchboard.report_primary_failure("qq", "unavailable", detail="circuit_open")
        await asyncio.sleep(0)
        assert ctx.switchboard.failover.state_for("qq-assistant") == "failover_active"
        assert ctx.gate.notify_owner.call_count == 1
        b = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="熔断放行")
        assert (await pump(ctx, b)).tags.route.action != "record_only"
        assert probes == 2
    finally:
        await ctx.switchboard.stop()
        await client.aclose()


@pytest.mark.asyncio
async def test_stale_probe_cannot_override_newer_status_callback(ctx):
    mock_effects(ctx)
    _setup_qq_channels(ctx, rule_kwargs={"probe_interval_s": 5.0, "unhealthy_after_s": 60.0})
    probe_started = asyncio.Event()
    release_probe = asyncio.Event()

    async def handler(request):
        probe_started.set()
        await release_probe.wait()
        return httpx.Response(200, json={"ok": True, "status": "live"})

    client = _install_health_client(ctx, handler)
    rule = ctx.config.current.routing.channel_failover[0]
    try:
        task = asyncio.create_task(ctx.switchboard.failover.evaluate(rule))
        await probe_started.wait()
        # Newer explicit status arrives while probe is in flight.
        ctx.switchboard.report_primary_status("qq", "circuit_open", detail="kick_breaker")
        release_probe.set()
        state = await task
        await asyncio.sleep(0)
        assert state == "failover_active"
        assert ctx.switchboard.failover.state_for("qq-assistant") == "failover_active"
        assert ctx.gate.notify_owner.call_count == 1
    finally:
        await ctx.switchboard.stop()
        await client.aclose()


@pytest.mark.asyncio
async def test_primary_disabled_and_identity_change_invalidate_cache_immediately(ctx):
    mock_effects(ctx)
    _setup_qq_channels(ctx, rule_kwargs={"probe_interval_s": 300.0})

    def handler(request):
        return httpx.Response(200, json={"ok": True, "status": "live"})

    client = _install_health_client(ctx, handler)
    try:
        b0 = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="健康缓存")
        assert (await pump(ctx, b0)).tags.route.action == "record_only"
        assert ctx.switchboard.failover.state_for("qq-assistant") == "primary_active"

        # Disabling primary channel bypasses the 300s healthy cache immediately.
        primary = next(c for c in ctx.config.current.channels.channels if c.id == "qq")
        primary.enabled = False
        b1 = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="停用后立即接管")
        assert (await pump(ctx, b1)).tags.route.action != "record_only"
        assert ctx.switchboard.failover.state_for("qq-assistant") == "failover_active"

        # Re-enabling on a new endpoint resets rule state cleanly.
        primary.enabled = True
        primary.endpoint = "http://127.0.0.1:19199/qq"
        b2 = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="新地址恢复")
        assert (await pump(ctx, b2)).tags.route.action == "record_only"
        assert ctx.switchboard.failover.state_for("qq-assistant") == "primary_active"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_periodic_background_probe_transitions_without_inbound_traffic_and_hot_reloads(ctx):
    mock_effects(ctx)
    _setup_qq_channels(ctx, rule_kwargs={
        "probe_interval_s": 0.05,
        "unhealthy_after_s": 60.0,
        "recover_after_s": 0.0,
    })
    health = {"body": {"ok": True, "status": "live"}}

    def handler(request):
        return httpx.Response(200, json=health["body"])

    client = _install_health_client(ctx, handler)
    try:
        # Start with rules -> background probe task runs even with zero inbound messages.
        await ctx.switchboard.start()
        assert ctx.switchboard.failover.background_running()
        for _ in range(20):
            if ctx.switchboard.failover.state_for("qq-assistant") == "primary_active":
                break
            await asyncio.sleep(0.03)
        assert ctx.switchboard.failover.state_for("qq-assistant") == "primary_active"

        # Primary trips circuit_open with zero inbound traffic -> auto failover & owner notice.
        health["body"] = {"ok": False, "status": "circuit_open"}
        for _ in range(20):
            if ctx.switchboard.failover.state_for("qq-assistant") == "failover_active":
                break
            await asyncio.sleep(0.03)
        assert ctx.switchboard.failover.state_for("qq-assistant") == "failover_active"
        assert ctx.gate.notify_owner.call_count == 1

        # Primary recovers -> auto return to primary_active & owner recovery notice.
        health["body"] = {"ok": True, "status": "live"}
        for _ in range(20):
            if ctx.switchboard.failover.state_for("qq-assistant") == "primary_active":
                break
            await asyncio.sleep(0.03)
        assert ctx.switchboard.failover.state_for("qq-assistant") == "primary_active"
        assert ctx.gate.notify_owner.call_count == 2

        # Hot reload clearing rules stops the background task cleanly.
        ctx.config.current.routing.channel_failover = []
        ctx.config.version += 1
        ctx.switchboard.failover.sync_background()
        assert not ctx.switchboard.failover.background_running()
    finally:
        await ctx.switchboard.stop()
        await client.aclose()


@pytest.mark.asyncio
async def test_failover_notify_owner_can_be_disabled(ctx):
    mock_effects(ctx)
    _setup_qq_channels(ctx, rule_kwargs={"notify_owner": False})
    failover = ChannelFailover(ctx)
    ctx.switchboard.failover = failover

    def handler(request):
        return httpx.Response(200, json={"ok": False})

    client = _install_health_client(ctx, handler)
    try:
        batch = await _accept_on(ctx, channel="qqbot", place=SHARED_GROUP, text="静默通知测试")
        done = await pump(ctx, batch)
        assert done.tags.route.action != "record_only"
        assert failover.state_for("qq-assistant") == "failover_active"
        ctx.gate.notify_owner.assert_not_called()
    finally:
        await client.aclose()
