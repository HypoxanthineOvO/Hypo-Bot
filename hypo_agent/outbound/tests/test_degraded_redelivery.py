import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from hypo_agent.comms import VERBATIM_SEND_PREFIX
from hypo_agent.config.models import NotifyRoute
from hypo_agent.schema import Event, OwnerTarget, Place, SendContent
from hypo_agent.store.journal_archive import archive_old_journal


def queued(ctx, request):
    row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?",
        (f"degraded_notify:{request.id}",)).fetchone()
    return json.loads(row[0]) if row else None


def journal(ctx, request):
    return [entry for entry in ctx.store.journal.list() if entry.refs.snd_id == request.id and entry.module in ("A4", "E5")]


@pytest.fixture
def advance(ctx, monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(ctx, "now", lambda: now)

    def clock(seconds):
        nonlocal now
        now += timedelta(seconds=seconds)
    return clock


@pytest.fixture
def degrade(ctx, make_send, adapter, advance):
    async def send(*, recovery=None, snd_id=None, content=None, topic=None):
        notify = ctx.config.current.notify
        notify.important = NotifyRoute(channel_id="sim_wechat", place_id="owner-direct")
        notify.fallbacks = [NotifyRoute(channel_id="console", place_id="owner")]
        ctx.config.current.runtime.retries = 0
        request = make_send(kind="notify_owner", target=OwnerTarget(owner_tier="important", topic=topic))
        if snd_id is not None:
            request.id = snd_id
        if content is not None:
            request.content = content
        original_send_finished = False

        def handle(req):
            if original_send_finished:
                assert recovery is not None, "补发不应调用适配器"
                return recovery(req)
            if req.url.path == "/sim_wechat/v1/capabilities":
                return httpx.Response(200, json={"can_send": True})
            assert (req.method, req.url.path) == ("POST", "/sim_wechat/v1/send")
            assert json.loads(req.content)["snd_id"] == request.id
            return httpx.Response(503, headers={"X-Hypo-Send-Outcome": "not_sent"},
                                  json={"code": "unavailable", "message": "渠道离线"})

        adapter(handle)
        result = await ctx.outbound.send(request)
        original_send_finished = True
        assert result.status == "sent"
        assert ctx.store.get_send_route(request.id) == "console:owner"
        return result
    return send


def external_adapter(calls, *, post=None, query=None, capabilities=None):
    def handle(req):
        calls.append((req.method, req.url.path))
        if req.url.path.endswith("/capabilities"):
            if capabilities is not None:
                return capabilities(req)
            return httpx.Response(200, json={"can_send": True})
        if req.method == "POST":
            assert req.url.path.endswith("/v1/send")
            return post(req) if post else httpx.Response(200, json={"channel_message_id": "external"})
        assert query is not None
        return query(req)
    return handle


async def test_recovery_loop_redelivers_console_fallback_once(ctx, degrade, advance):
    calls, posts = [], []

    def post(req):
        posts.append(json.loads(req.content))
        ctx.stopping.set()
        return httpx.Response(200, json={"channel_message_id": "external"})

    request = await degrade(recovery=external_adapter(calls, post=post))
    redeliver_id = f"snd_redeliver_{request.id}"
    assert queued(ctx, request) == {
        "snd_id": request.id, "tier": "important", "fallback_from": ["sim_wechat"],
        "created_at": ctx.now().isoformat(), "attempts": 0,
        "next_at": (ctx.now() + timedelta(seconds=30)).isoformat(),
        "redeliver_id": redeliver_id, "ambiguous": False, "last_route": None,
        "last_endpoint": None, "last_topic": None, "last_prefix_skipped": False, "frozen_posts": {},
    }
    original = journal(ctx, request)[-1]
    assert original.outcome == "failed" and original.detail["degraded"] is True

    advance(30)
    await asyncio.wait_for(ctx.outbound.recovery_loop(), timeout=1)
    await ctx.outbound.reconcile_degraded()

    assert [wire["snd_id"] for wire in posts] == [redeliver_id]
    assert posts[0]["place_id"] == "owner-direct"
    assert posts[0]["content"][0]["text"] == "测试消息"
    assert "topic" not in posts[0]
    assert calls == [("GET", "/sim_wechat/v1/capabilities"), ("POST", "/sim_wechat/v1/send")]
    assert queued(ctx, request) is None
    assert ctx.store.sends.require(request.id) == request
    assert ctx.store.sends.get(redeliver_id) is None
    assert ctx.store.get_send_route(request.id) == "console:owner"
    entry = journal(ctx, request)[-1]
    assert entry.outcome == "ok"
    assert entry.detail == {
        "phase": "redelivery", "degraded_redelivered": True, "route": "sim_wechat:owner-direct",
        "redeliver_id": redeliver_id, "channel_message_id": "external",
    }


@pytest.mark.parametrize("age, text, expected", [
    (299, "测试消息", "测试消息"),
    (300, "测试消息", "（延迟补发）测试消息"),
    (300, "（延迟补发）测试消息", "（延迟补发）测试消息"),
])
async def test_delay_prefix_only_changes_first_non_null_wire_text(ctx, degrade, advance, age, text, expected):
    posts = []

    def post(req):
        posts.append(json.loads(req.content))
        return httpx.Response(200, json={"channel_message_id": "external"})

    content = [SendContent(type="text", text=part) for part in (None, text, "第二段")]
    request = await degrade(recovery=external_adapter([], post=post), content=content)
    advance(age)
    await ctx.outbound.reconcile_degraded()

    assert [[part["text"] for part in body["content"]] for body in posts] == [[None, expected, "第二段"]]
    assert ctx.store.sends.require(request.id).content == content


async def test_delayed_verbatim_redelivery_preserves_id_prefix_and_text(ctx, degrade, advance):
    posts = []

    def post(req):
        posts.append(json.loads(req.content))
        return httpx.Response(200, json={"channel_message_id": "verbatim"})

    def capabilities(req):
        return httpx.Response(200, json={"can_send": True, "render_markdown_plain": True})

    original = "  **原样**  \n\n\n`code`\n"
    request = await degrade(
        recovery=external_adapter([], post=post, capabilities=capabilities),
        snd_id=f"{VERBATIM_SEND_PREFIX}example", content=[SendContent(type="text", text=original)],
    )
    assert queued(ctx, request)["redeliver_id"] == f"{VERBATIM_SEND_PREFIX}redeliver_example"
    advance(301)
    await ctx.outbound.reconcile_degraded()

    wire, = posts
    assert wire["snd_id"] == f"{VERBATIM_SEND_PREFIX}redeliver_example"
    assert wire["content"][0]["text"] == original
    assert queued(ctx, request) is None
    assert journal(ctx, request)[-1].detail["delayed"] is True


@pytest.mark.parametrize("text, plain, expected, skipped", [
    ("测" * 4000, False, "测" * 4000, True),
    ("**词**" + "测" * 3993, True, "（延迟补发）词" + "测" * 3993, False),
    ("**词**" + "测" * 3998, True, "词" + "测" * 3998, True),
])
async def test_delay_prefix_respects_prepared_text_limit(ctx, degrade, advance, text, plain, expected, skipped):
    posts = []

    def post(req):
        wire = json.loads(req.content)
        assert sum(len(part["text"] or "") for part in wire["content"]) <= 4000
        posts.append(wire)
        return httpx.Response(200, json={"channel_message_id": "within-limit"})

    def capabilities(req):
        return httpx.Response(200, json={"can_send": True, "max_text_len": 4000, "render_markdown_plain": plain})

    request = await degrade(recovery=external_adapter([], post=post, capabilities=capabilities),
                            content=[SendContent(type="text", text=text)])
    advance(301)
    await ctx.outbound.reconcile_degraded()

    wire, = posts
    assert wire["content"][0]["text"] == expected
    assert queued(ctx, request) is None
    detail = journal(ctx, request)[-1].detail
    assert detail["delayed"] is True
    assert detail.get("delay_prefix_skipped") == ("exceeds_max_text_len" if skipped else None)


async def test_redelivery_reuses_first_post_bytes_after_clock_and_config_changes(ctx, degrade, advance):
    posts = []
    render_plain = False

    def capabilities(req):
        return httpx.Response(200, json={"supports_topics": True, "render_markdown_plain": render_plain})

    def post(req):
        posts.append(req.content)
        if len(posts) == 1:
            raise httpx.ReadTimeout("补发没有回执")
        if req.content != posts[0]:
            return httpx.Response(409, json={"code": "conflict", "message": "request fingerprint changed"})
        return httpx.Response(200, json={"channel_message_id": "retried"})

    request = await degrade(
        recovery=external_adapter([], post=post, capabilities=capabilities,
                                  query=lambda _: httpx.Response(200, json={"state": "not_seen"})),
        topic="alerts", content=[SendContent(type="text", text="**内容**")],
    )
    route = ctx.config.current.notify.important
    route.topics["alerts"] = "12"
    advance(290)
    await ctx.outbound.reconcile_degraded()

    pending = queued(ctx, request)
    first = json.loads(posts[0])
    assert first["content"][0]["text"] == "**内容**" and first["topic"] == "12"
    assert pending["last_topic"] == "12"
    saved = list(pending["frozen_posts"].values())
    assert len(saved) == 1 and saved[0]["delayed"] is False and saved[0]["wire"] == first
    assert saved[0]["route"] == "sim_wechat:owner-direct"

    route.topics["alerts"] = "34"
    render_plain = True
    advance(60)
    await ctx.outbound.reconcile_degraded()

    assert posts == [posts[0], posts[0]]
    assert queued(ctx, request) is None
    assert journal(ctx, request)[-1].detail["delayed"] is True


@pytest.mark.parametrize("query_result", [
    {"state": "sent", "channel_message_id": "already-delivered"},
    {"state": "not_seen"},
    {"state": "sent"},
    None,
])
async def test_ambiguous_post_queries_before_retry(ctx, degrade, advance, query_result):
    calls, posts = [], []

    def post(req):
        posts.append(json.loads(req.content))
        if len(posts) == 1:
            raise httpx.ReadTimeout("补发没有回执")
        return httpx.Response(200, json={"channel_message_id": "retried"})

    def query(req):
        if query_result is None:
            raise httpx.ConnectError("查询不可用")
        return httpx.Response(200, json=query_result)

    request = await degrade(recovery=external_adapter(calls, post=post, query=query))
    ctx.config.current.notify.fallbacks.insert(0, NotifyRoute(channel_id="sim_tg", place_id="owner-direct"))
    await ctx.outbound.reconcile_degraded(respect_backoff=False)

    pending = queued(ctx, request)
    assert pending is not None
    assert pending["ambiguous"] is True and pending["last_route"] == "sim_wechat:owner-direct"
    assert pending["attempts"] == 1
    assert pending["next_at"] == (ctx.now() + timedelta(seconds=60)).isoformat()
    assert calls == [("GET", "/sim_wechat/v1/capabilities"), ("POST", "/sim_wechat/v1/send")]

    advance(60)
    await ctx.outbound.reconcile_degraded()
    assert calls[2:4] == [("GET", "/sim_wechat/v1/capabilities"),
                         ("GET", f"/sim_wechat/v1/send/{pending['redeliver_id']}")]

    if query_result and query_result["state"] == "not_seen":
        assert calls[4:] == [("GET", "/sim_wechat/v1/capabilities"), ("POST", "/sim_wechat/v1/send")]
        assert [wire["snd_id"] for wire in posts] == [pending["redeliver_id"]] * 2
        assert journal(ctx, request)[-1].detail["channel_message_id"] == "retried"
        assert queued(ctx, request) is None
    else:
        assert len(posts) == 1 and len(calls) == 4
        if query_result and query_result.get("channel_message_id"):
            assert queued(ctx, request) is None
            assert journal(ctx, request)[-1].detail["channel_message_id"] == "already-delivered"
        else:
            pending = queued(ctx, request)
            assert pending["ambiguous"] is True and pending["last_route"] == "sim_wechat:owner-direct"
            assert pending["attempts"] == 2
            assert pending["next_at"] == (ctx.now() + timedelta(seconds=180)).isoformat()


@pytest.mark.parametrize("legacy", [False, True])
async def test_interrupted_post_attempt_queries_persisted_route(ctx, degrade, advance, legacy):
    calls = []

    def interrupt(req):
        raise asyncio.CancelledError

    def query(req):
        return httpx.Response(200, json={"state": "sent", "channel_message_id": "confirmed"})

    request = await degrade(recovery=external_adapter(calls, post=interrupt, query=query))
    advance(30)
    with pytest.raises(asyncio.CancelledError):
        await ctx.outbound.reconcile_degraded()
    pending = queued(ctx, request)
    assert pending["ambiguous"] is True and pending["last_route"] == "sim_wechat:owner-direct"
    if legacy:
        for field in ("last_endpoint", "last_topic", "last_prefix_skipped", "frozen_posts"):
            pending.pop(field)
        ctx.store.db.execute("UPDATE meta SET value=? WHERE key=?",
                             (json.dumps(pending), f"degraded_notify:{request.id}"))

    await ctx.outbound.reconcile_degraded()
    assert calls == [("GET", "/sim_wechat/v1/capabilities"), ("POST", "/sim_wechat/v1/send"),
                     ("GET", "/sim_wechat/v1/capabilities"),
                     ("GET", f"/sim_wechat/v1/send/{pending['redeliver_id']}")]
    assert queued(ctx, request) is None


async def test_definite_redelivery_failure_tries_next_external_route(ctx, degrade, advance):
    calls, posts = [], []

    def post(req):
        posts.append(json.loads(req.content)["snd_id"])
        if req.url.path.startswith("/sim_wechat/"):
            return httpx.Response(403, json={"code": "forbidden", "message": "渠道拒绝发送"})
        return httpx.Response(200, json={"channel_message_id": "fallback"})

    request = await degrade(recovery=external_adapter(calls, post=post))
    redeliver_id = queued(ctx, request)["redeliver_id"]
    ctx.config.current.notify.fallbacks.insert(0, NotifyRoute(channel_id="sim_tg", place_id="owner-direct"))
    advance(30)
    await ctx.outbound.reconcile_degraded()

    assert calls == [("GET", "/sim_wechat/v1/capabilities"), ("POST", "/sim_wechat/v1/send"),
                     ("GET", "/sim_tg/v1/capabilities"), ("POST", "/sim_tg/v1/send")]
    assert posts == [redeliver_id, redeliver_id]
    assert queued(ctx, request) is None
    assert journal(ctx, request)[-1].detail["route"] == "sim_tg:owner-direct"


@pytest.mark.parametrize("disabled", [True, False])
async def test_ambiguous_redelivery_waits_if_original_channel_cannot_send(ctx, degrade, advance, disabled):
    calls = []

    def post(req):
        raise httpx.ReadTimeout("补发没有回执")

    request = await degrade(recovery=external_adapter(calls, post=post))
    ctx.config.current.notify.fallbacks.insert(0, NotifyRoute(channel_id="sim_tg", place_id="owner-direct"))
    advance(30)
    await ctx.outbound.reconcile_degraded()
    assert queued(ctx, request)["ambiguous"] is True

    channel = next(channel for channel in ctx.config.current.channels.channels if channel.id == "sim_wechat")
    if disabled:
        channel.enabled = False
    else:
        channel.seen_from = "owner"
    advance(60)
    await ctx.outbound.reconcile_degraded()

    pending = queued(ctx, request)
    assert pending["ambiguous"] is True and pending["last_route"] == "sim_wechat:owner-direct"
    assert pending["attempts"] == 2
    assert calls == [("GET", "/sim_wechat/v1/capabilities"), ("POST", "/sim_wechat/v1/send")]


@pytest.mark.parametrize("changed", ["endpoint", "can_send", "read_only", "capabilities_unavailable", "legacy"])
async def test_ambiguous_redelivery_requires_same_sendable_endpoint(ctx, degrade, advance, changed):
    calls = []
    live_caps = {"can_send": True}

    def post(req):
        raise httpx.ReadTimeout("补发没有回执")

    def capabilities(req):
        if not live_caps:
            raise httpx.ConnectError("能力查询不可用")
        return httpx.Response(200, json=live_caps)

    def query(req):
        return httpx.Response(200, json={"state": "not_seen"})

    request = await degrade(recovery=external_adapter(calls, post=post, query=query, capabilities=capabilities))
    notify = ctx.config.current.notify
    notify.fallbacks.insert(0, NotifyRoute(channel_id="sim_tg", place_id="owner-direct"))
    channel = next(ch for ch in ctx.config.current.channels.channels if ch.id == "sim_wechat")
    advance(30)
    await ctx.outbound.reconcile_degraded()
    first = queued(ctx, request)
    assert first["ambiguous"] is True and first["last_endpoint"] == channel.endpoint

    if changed == "endpoint":
        channel.endpoint += "/replacement"
    elif changed == "capabilities_unavailable":
        live_caps.clear()
    elif changed == "legacy":
        first.pop("last_endpoint")
        ctx.store.db.execute("UPDATE meta SET value=? WHERE key=?",
                             (json.dumps(first), f"degraded_notify:{request.id}"))
    else:
        live_caps[changed] = changed == "read_only"
    advance(60)
    await ctx.outbound.reconcile_degraded()

    pending = queued(ctx, request)
    assert pending["ambiguous"] is True and pending.get("last_endpoint") == first.get("last_endpoint")
    assert pending["attempts"] == 2
    first_calls = [("GET", "/sim_wechat/v1/capabilities"), ("POST", "/sim_wechat/v1/send")]
    expected = first_calls + ([] if changed == "endpoint" else [first_calls[0]])
    if changed == "legacy":
        expected.append(("GET", f"/sim_wechat/v1/send/{first['redeliver_id']}"))
    assert calls == expected


async def test_ambiguous_redelivery_queries_when_current_routing_is_console_only(ctx, degrade, advance, monkeypatch):
    calls = []

    def post(req):
        raise httpx.ReadTimeout("补发没有回执")

    request = await degrade(recovery=external_adapter(calls, post=post, query=lambda _: httpx.Response(
        200, json={"state": "sent", "channel_message_id": "confirmed"})))
    advance(30)
    await ctx.outbound.reconcile_degraded()
    pending = queued(ctx, request)
    notify = ctx.config.current.notify
    notify.important = NotifyRoute(channel_id="console", place_id="owner")

    def resolve_target(req):
        calls.append(("resolve", "console:owner"))
        return ["console:owner"]

    monkeypatch.setattr(ctx.gate, "resolve_target", resolve_target)
    advance(60)
    await ctx.outbound.reconcile_degraded()

    assert calls == [("GET", "/sim_wechat/v1/capabilities"), ("POST", "/sim_wechat/v1/send"),
                     ("GET", "/sim_wechat/v1/capabilities"),
                     ("GET", f"/sim_wechat/v1/send/{pending['redeliver_id']}")]
    assert queued(ctx, request) is None
    assert journal(ctx, request)[-1].detail["channel_message_id"] == "confirmed"


@pytest.mark.parametrize("receipt, ref", [("external", "external"), ("tg:legacy:owner-direct:12345", "12345")])
async def test_external_receipt_resolves_reply_to_console_send(ctx, degrade, advance, receipt, ref):
    posts = []

    def post(req):
        posts.append(json.loads(req.content))
        raise httpx.ReadTimeout("补发没有回执")

    request = await degrade(recovery=external_adapter(
        [], post=post,
        capabilities=lambda _: httpx.Response(200, json={"supports_topics": True}),
        query=lambda _: httpx.Response(200, json={"state": "sent", "channel_message_id": receipt}),
    ), topic="alerts")
    channel = next(ch for ch in ctx.config.current.channels.channels if ch.id == "sim_tg")
    channel.id = "tg"
    route = NotifyRoute(channel_id="tg", place_id="owner-direct", topics={"alerts": "0042"})
    ctx.config.current.notify.important = route
    advance(30)
    await ctx.outbound.reconcile_degraded()

    pending = queued(ctx, request)
    wire, = posts
    assert wire["topic"] == "0042"
    route.topics["alerts"] = "72"
    advance(60)
    await ctx.outbound.reconcile_degraded()

    at = ctx.now()
    place = Place(id="owner-direct:42", kind="group", title="Topic")
    reply = Event(id="evt_redeliver_reply", kind="message", bat_id="bat_redeliver_reply", dedup_key="tg:reply",
                  occurred_at=at + timedelta(seconds=1), received_at=at + timedelta(seconds=1),
                  channel_id="tg", place=place, reply_to=ref)
    assert queued(ctx, request) is None
    raw, = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (f"redeliver_receipt:{request.id}",)).fetchone()
    assert json.loads(raw) == {
        "snd_id": request.id, "redeliver_id": pending["redeliver_id"], "place_key": "tg:owner-direct:42",
        "channel_id": "tg", "channel_message_id": receipt, "topic": "0042", "at": at.isoformat(),
    }
    assert ctx.store.reply_targets_assistant(reply)
    item = ctx.store.resolve_reply_target(reply)
    assert item.send == request.model_copy(update={"channel_message_id": receipt})
    assert (item.at, item.place_key, item.role, item.speaker, item.from_node) == (
        at, "tg:owner-direct:42", "assistant", "核心", "core")
    assert item.event is None
    assert ctx.store.get_send_route(request.id) == "console:owner"
    assert ctx.store.sends.require(request.id) == request

    wrong_topic = reply.model_copy(update={"place": place.model_copy(update={"id": "owner-direct:72"})})
    assert not ctx.store.reply_targets_assistant(wrong_topic)
    assert ctx.store.resolve_reply_target(wrong_topic) is None

    echo = reply.model_copy(update={"id": "evt_redeliver_echo", "dedup_key": f"tg:{receipt}",
        "seen_from": "assistant", "from_self": True, "reply_to": None, "occurred_at": at})
    ctx.store.events.put(echo)
    assert ctx.store.resolve_reply_target(reply).event == echo
    assert ctx.store.resolve_reply_target(reply.model_copy(update={"reply_to": echo.id})).send == item.send


def test_timeline_uses_archived_send_times_with_a4_precedence(ctx, make_send, advance):
    request = make_send(kind="notify_owner", target=OwnerTarget(owner_tier="important"), status="sent")
    store = ctx.store
    store.sends.put(request)
    store.set_send_route(request.id, "console:owner")
    base = ctx.now()
    def assert_time(expected):
        item, = store.recent_owner_sends(since=base)
        assert item.snd_id == request.id and item.at == expected

    def log_send(module):
        advance(1)
        ctx.log(request.trace_id, module, "send", "记录发送结果", outcome="ok", refs={"snd_id": request.id})
        return ctx.now()

    def archive():
        result = archive_old_journal(store, now=ctx.now() + timedelta(days=15), min_keep_rows=0)
        assert result["archived"] == result["deleted"] > 0
        assert not journal(ctx, request)

    e4_archived = log_send("E4")
    archive()
    assert_time(e4_archived)
    assert_time(log_send("E4"))
    a4_archived = log_send("A4")
    archive()
    assert_time(a4_archived)
    log_send("E4")
    assert_time(a4_archived)
    assert_time(log_send("A4"))


@pytest.mark.parametrize("prefix", ["snd_gate_block_", "snd_ops_alert_console_"])
async def test_excluded_ids_never_enqueue(ctx, degrade, monkeypatch, prefix):
    monkeypatch.setattr(ctx.gate, "resolve_target", lambda _: ["sim_wechat:owner-direct", "console:owner"])
    request = await degrade(snd_id=prefix + "excluded")

    assert journal(ctx, request)[-1].detail["degraded"] is True
    assert queued(ctx, request) is None


async def test_degraded_notification_expires_at_24_hours(ctx, degrade, advance):
    request = await degrade()
    advance(24 * 3600)
    await ctx.outbound.reconcile_degraded()

    assert queued(ctx, request) is None
    assert ctx.store.sends.require(request.id) == request
    entry = journal(ctx, request)[-1]
    assert entry.summary == "降级通知超过 24 小时外网未恢复，已停止补发"
    assert entry.outcome == "skipped"


async def test_backoff_defers_unroutable_notification_until_next_at(ctx, degrade, advance):
    calls = []
    request = await degrade(recovery=external_adapter(calls))
    notify = ctx.config.current.notify
    external = notify.important
    notify.important = NotifyRoute(channel_id="console", place_id="owner")

    advance(29)
    await ctx.outbound.reconcile_degraded()
    assert queued(ctx, request)["attempts"] == 0 and calls == []

    advance(1)
    await ctx.outbound.reconcile_degraded()
    pending = queued(ctx, request)
    assert pending["attempts"] == 1 and calls == []
    assert pending["next_at"] == (ctx.now() + timedelta(seconds=60)).isoformat()

    notify.important = external
    advance(59)
    await ctx.outbound.reconcile_degraded()
    assert queued(ctx, request) == pending and calls == []

    advance(1)
    await ctx.outbound.reconcile_degraded()
    assert calls == [("GET", "/sim_wechat/v1/capabilities"), ("POST", "/sim_wechat/v1/send")]
    assert queued(ctx, request) is None


@pytest.mark.parametrize("dry_run_setting", ["global", "place", "channel", "during_check"])
async def test_dry_run_clears_queue_without_writing_send_record(ctx, degrade, advance, dry_run_setting):
    gate = ctx.config.current.gate
    calls = []

    def capabilities(req):
        assert dry_run_setting == "during_check"
        gate.dry_run = True
        return httpx.Response(200, json={"can_send": True})

    request = await degrade(recovery=external_adapter(calls, capabilities=capabilities))
    redeliver_id = queued(ctx, request)["redeliver_id"]
    if dry_run_setting == "global":
        gate.dry_run = True
    elif dry_run_setting == "place":
        gate.dry_run_places = ["sim_wechat:owner-direct"]
    elif dry_run_setting == "channel":
        gate.dry_run_channels = ["sim_wechat"]

    advance(30)
    await ctx.outbound.reconcile_degraded()

    assert calls == ([("GET", "/sim_wechat/v1/capabilities")] if dry_run_setting == "during_check" else [])
    assert queued(ctx, request) is None
    assert ctx.store.sends.require(request.id) == request
    assert ctx.store.sends.get(redeliver_id) is None
    entry = journal(ctx, request)[-1]
    assert entry.module == "E5" and entry.outcome == "skipped"
    assert entry.summary == "演习模式，跳过降级外网补发"


async def test_route_change_on_same_adapter_reuses_frozen_destination_and_wire(ctx, degrade, advance):
    posts, first_raw = [], None

    def post(req):
        nonlocal first_raw
        body = json.loads(req.content)
        posts.append((body["place_id"], body["content"][0]["text"]))
        if first_raw is None:
            first_raw = req.content
            raise httpx.ReadTimeout("补发没有回执")
        if req.content != first_raw:
            return httpx.Response(409, json={"code": "conflict", "message": "fingerprint mismatch"})
        return httpx.Response(200, json={"channel_message_id": "tg-ok"})

    request = await degrade(recovery=external_adapter(
        [], post=post, query=lambda _: httpx.Response(200, json={"state": "not_seen"}),
    ))
    ctx.config.current.notify.important = NotifyRoute(channel_id="sim_tg", place_id="owner-direct")
    advance(290)
    await ctx.outbound.reconcile_degraded()

    ctx.config.current.notify.important = NotifyRoute(channel_id="sim_tg", place_id="new-place")
    advance(60)
    await ctx.outbound.reconcile_degraded()

    assert posts == [("owner-direct", "测试消息"), ("owner-direct", "测试消息")]
    assert queued(ctx, request) is None
    assert journal(ctx, request)[-1].detail["route"] == "sim_tg:owner-direct"


async def test_fallback_adapter_evaluates_delay_prefix_using_its_own_max_text_len(ctx, degrade, advance):
    posts = []
    original = "测" * 4000

    def capabilities(req):
        limit = 10000 if req.url.path.startswith("/sim_tg/") else 4000
        return httpx.Response(200, json={"can_send": True, "max_text_len": limit})

    def post(req):
        body = json.loads(req.content)
        channel = req.url.path.split("/")[1]
        posts.append((channel, len(body["content"][0]["text"])))
        if channel == "sim_tg":
            return httpx.Response(403, json={"code": "forbidden", "message": "explicit refusal"})
        return httpx.Response(200, json={"channel_message_id": "wx-ok"})

    request = await degrade(
        recovery=external_adapter([], post=post, capabilities=capabilities),
        content=[SendContent(type="text", text=original)],
    )
    notify = ctx.config.current.notify
    notify.important = NotifyRoute(channel_id="sim_tg", place_id="owner-direct")
    notify.fallbacks = [
        NotifyRoute(channel_id="sim_wechat", place_id="owner-direct"),
        NotifyRoute(channel_id="console", place_id="owner"),
    ]
    advance(301)
    await ctx.outbound.reconcile_degraded()

    assert posts == [("sim_tg", 4006), ("sim_wechat", 4000)]
    assert queued(ctx, request) is None
    detail = journal(ctx, request)[-1].detail
    assert detail["route"] == "sim_wechat:owner-direct"
    assert detail["delay_prefix_skipped"] == "exceeds_max_text_len"


async def test_wechat_send_status_loss_prevents_cross_channel_duplicate_delivery(ctx, make_send, adapter, advance,
                                                                                 tmp_path):
    from adapters.kit import AdapterStore
    from adapters.wechat.config import ChannelBinding, WechatConfig
    from adapters.wechat.service import WechatAdapter

    notify = ctx.config.current.notify
    notify.important = NotifyRoute(channel_id="sim_wechat", place_id="owner-direct")
    notify.fallbacks = [
        NotifyRoute(channel_id="sim_tg", place_id="owner-direct"),
        NotifyRoute(channel_id="console", place_id="owner"),
    ]
    ctx.config.current.runtime.retries = 0
    posts, delivered = [], []
    phase = 0
    wx_up = True
    channel = next(ch for ch in ctx.config.current.channels.channels if ch.id == "sim_wechat")
    store = AdapterStore(tmp_path / "adapter")
    wechat = WechatAdapter(WechatConfig(channels=[ChannelBinding(
        channel_id="sim_wechat", account="a", allow_send=True, send_token_file="send.tok", send_allow_all=True,
    )]), [channel], store, None, None, "http://core")
    wechat.can_send = lambda _channel: wx_up

    async def handle(req):
        nonlocal wx_up
        ch = req.url.path.split("/")[1]
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send": wx_up if ch == "sim_wechat" else True})
        if phase == 0:
            return httpx.Response(503, headers={"X-Hypo-Send-Outcome": "not_sent"},
                                  json={"code": "unavailable", "message": "offline"})
        if req.method == "GET":
            wx_up = False
            status = await wechat.send_status(ch, req.url.path.rsplit("/", 1)[-1])
            return httpx.Response(200, json=status.model_dump())
        body = json.loads(req.content)
        posts.append((ch, body["place_id"]))
        delivered.append(ch)
        if ch == "sim_wechat":
            wechat._save_send_row(ch, body["snd_id"], "owner-direct", "task-1", "sent", "wx-msg-1", None)
            raise httpx.ReadTimeout("微信回执丢失")
        return httpx.Response(200, json={"channel_message_id": "tg-msg-1"})

    adapter(handle)
    request = make_send(kind="notify_owner", target=OwnerTarget(owner_tier="important"))
    assert (await ctx.outbound.send(request)).status == "sent"
    assert ctx.store.get_send_route(request.id) == "console:owner"

    phase = 1
    advance(30)
    await ctx.outbound.reconcile_degraded()

    advance(60)
    await ctx.outbound.reconcile_degraded()
    store.close()

    assert delivered == ["sim_wechat"]
    assert posts == [("sim_wechat", "owner-direct")]
    assert queued(ctx, request) is None
    assert journal(ctx, request)[-1].detail["channel_message_id"] == "wx-msg-1"


async def test_legacy_frozen_wires_migrates_without_changing_wire_on_retry(ctx, degrade, advance):
    posts = []

    def post(req):
        body = json.loads(req.content)
        posts.append(body)
        if len(posts) == 1:
            raise httpx.ReadTimeout("补发没有回执")
        if body != posts[0]:
            return httpx.Response(409, json={"code": "conflict", "message": "fingerprint mismatch"})
        return httpx.Response(200, json={"channel_message_id": "ok"})

    request = await degrade(
        recovery=external_adapter([], post=post, query=lambda _: httpx.Response(200, json={"state": "not_seen"})),
        content=[SendContent(type="text", text="a")],
    )
    advance(290)
    await ctx.outbound.reconcile_degraded()
    key = f"degraded_notify:{request.id}"
    state = queued(ctx, request)
    saved = next(iter(state.pop("frozen_posts").values()))
    state.pop("last_prefix_skipped", None)
    state["frozen_delayed"] = False
    state["frozen_wires"] = {f"{state['last_route']}@{state['last_endpoint']}": saved["wire"]}
    ctx.store.db.execute("UPDATE meta SET value=? WHERE key=?", (json.dumps(state), key))

    advance(60)
    await ctx.outbound.reconcile_degraded()

    assert posts == [posts[0], posts[0]]
    assert posts[1]["content"][0]["text"] == "a"
    assert queued(ctx, request) is None


async def test_silent_primary_place_does_not_skip_same_adapter_fallback_place(ctx, degrade, advance):
    from hypo_agent.schema import PlaceCard

    posts = []

    def post(req):
        body = json.loads(req.content)
        posts.append(body["place_id"])
        return httpx.Response(200, json={"channel_message_id": "fallback-place-ok"})

    request = await degrade(recovery=external_adapter([], post=post))
    ctx.store.places.put(PlaceCard(place_key="sim_tg:silent-group", title="silent", kind="group", speak_policy="silent"))
    notify = ctx.config.current.notify
    notify.important = NotifyRoute(channel_id="sim_tg", place_id="silent-group")
    notify.fallbacks = [
        NotifyRoute(channel_id="sim_tg", place_id="owner-direct"),
        NotifyRoute(channel_id="console", place_id="owner"),
    ]

    advance(30)
    await ctx.outbound.reconcile_degraded()

    assert posts == ["owner-direct"]
    assert queued(ctx, request) is None
    assert journal(ctx, request)[-1].detail["route"] == "sim_tg:owner-direct"


async def test_silent_and_dry_run_primary_place_skips_before_fallback(ctx, degrade, advance):
    from hypo_agent.schema import PlaceCard

    posts = []

    def post(req):
        posts.append(json.loads(req.content))
        return httpx.Response(200, json={"channel_message_id": "unexpected"})

    request = await degrade(recovery=external_adapter([], post=post))
    ctx.store.places.put(PlaceCard(place_key="sim_tg:silent-dry", title="silent-dry", kind="group", speak_policy="silent"))
    notify = ctx.config.current.notify
    notify.important = NotifyRoute(channel_id="sim_tg", place_id="silent-dry")
    notify.fallbacks = [
        NotifyRoute(channel_id="sim_tg", place_id="owner-direct"),
        NotifyRoute(channel_id="console", place_id="owner"),
    ]
    ctx.config.current.gate.dry_run_places = ["sim_tg:silent-dry"]

    advance(30)
    await ctx.outbound.reconcile_degraded()

    assert posts == []
    assert queued(ctx, request) is None
    entry = journal(ctx, request)[-1]
    assert entry.module == "E5" and entry.outcome == "skipped"
