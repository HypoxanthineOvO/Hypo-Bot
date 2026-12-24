from datetime import datetime, timedelta

import httpx
import pytest

from hypo_agent.outbound import build
from hypo_agent.outbound.engine import UNKNOWN_QUERY_TIMEOUT
from hypo_agent.schema import Error, Person, PersonTarget, PlaceCard, PlaceTarget


QUERY_PHASES = ['query_intent', 'query_result']


def pending(ctx, make_send):
    request = make_send(status='unknown', attempts=1)
    ctx.store.sends.put(request)
    ctx.store.set_send_route(request.id, 'sim_qq:project-group')
    return request


def phases(ctx, request):
    return [entry.detail['phase'] for entry in ctx.store.journal.list()
            if entry.module == 'A4' and entry.refs.snd_id == request.id]


async def test_periodic_reconcile_respects_persisted_backoff_and_manual_reconcile_bypasses_it(
        ctx, make_send, adapter):
    request = pending(ctx, make_send)
    calls = []

    def handle(req):
        calls.append(req.method)
        return httpx.Response(503, json={'code': 'unavailable', 'message': '排队中', 'retryable': True})

    adapter(handle)
    await ctx.outbound.reconcile(respect_backoff=True)
    state = ctx.outbound.query_state(request)
    assert state['attempts'] == 1
    assert datetime.fromisoformat(state['next_at']) - datetime.fromisoformat(state['last_logged_at']) == timedelta(seconds=5)
    ctx.outbound = build(ctx)
    await ctx.outbound.reconcile(respect_backoff=True)
    assert calls == ['GET']

    await ctx.outbound.reconcile()
    assert calls == ['GET', 'GET']
    state = ctx.outbound.query_state(request)
    assert state['attempts'] == 2
    ctx.clock_offset_s += 14
    await ctx.outbound.reconcile(respect_backoff=True)
    assert calls == ['GET', 'GET']
    ctx.clock_offset_s += 2
    await ctx.outbound.reconcile(respect_backoff=True)
    assert calls == ['GET', 'GET', 'GET']
    assert ctx.outbound.query_state(request)['attempts'] == 3


async def test_repeated_query_failures_only_log_hourly_and_on_error_change(ctx, make_send, adapter):
    request = pending(ctx, make_send)
    message = '排队中'
    code = 'unavailable'
    retry_after = 0

    def handle(req):
        assert req.method == 'GET'
        return httpx.Response(503, json={'code': code, 'message': message,
                                        'retryable': True, 'retry_after_s': retry_after})

    adapter(handle)
    await ctx.outbound.reconcile()
    assert phases(ctx, request) == QUERY_PHASES
    first_state = ctx.outbound.query_state(request)
    retry_after = 90
    await ctx.outbound.reconcile()
    assert phases(ctx, request) == QUERY_PHASES
    state = ctx.outbound.query_state(request)
    assert state['last_logged_at'] == first_state['last_logged_at']
    assert datetime.fromisoformat(state['next_at']) - ctx.now() > timedelta(seconds=89)
    assert ctx.store.sends.require(request.id).last_error.retry_after_s == 90

    ctx.clock_offset_s += 3601
    await ctx.outbound.reconcile()
    assert phases(ctx, request) == QUERY_PHASES * 2
    message = '连接断开'
    await ctx.outbound.reconcile()
    assert phases(ctx, request) == QUERY_PHASES * 3
    assert ctx.store.sends.require(request.id).last_error.message == '连接断开'
    code = 'timeout'
    await ctx.outbound.reconcile()
    assert phases(ctx, request) == QUERY_PHASES * 4
    assert ctx.store.sends.require(request.id).last_error.code == 'timeout'

    adapter(lambda _: httpx.Response(200, json={'state': 'sent', 'channel_message_id': 'resolved'}))
    await ctx.outbound.reconcile()
    saved = ctx.store.sends.require(request.id)
    assert (saved.status, saved.channel_message_id, saved.last_error) == ('sent', 'resolved', None)
    assert phases(ctx, request) == QUERY_PHASES * 4 + ['query_result']
    assert ctx.outbound.query_state(request) is None


@pytest.mark.parametrize('legacy', (False, True), ids=('persisted-state', 'historical-journal'))
async def test_stuck_send_fails_after_six_hours_without_resending(ctx, make_send, adapter, active_delivery, legacy):
    calls = []

    def handle(req):
        calls.append((req.method, req.url.path))
        if req.url.path.endswith('/v1/capabilities'):
            return httpx.Response(200, json={'can_send': True})
        return httpx.Response(503, json={'code': 'unavailable', 'message': '排队中', 'retryable': True})

    adapter(handle)
    if legacy:
        # 最早的流水已经超过 6 小时，最近一条远没有到 6 小时。
        node, delivery = active_delivery
        request = pending(ctx, make_send).model_copy(update={'from_node': node.id, 'dlv_id': delivery.id})
        ctx.store.sends.put(request)
        ctx.config.current.runtime.notify_recovered_sends = True
        ctx.clock_offset_s -= 6 * 3600 + 1
        ctx.outbound.record(request, '旧记录', phase='result', outcome='failed')
        ctx.clock_offset_s += 6 * 3600 + 1
        ctx.outbound.record(request, '最近一次失败', phase='query_result', outcome='failed')
        assert ctx.outbound.query_state(request) is None
    else:
        request = make_send()
        assert (await ctx.outbound.send(request)).status == 'unknown'
        assert ctx.outbound.query_state(request)['attempts'] == 1
        ctx.clock_offset_s += 6 * 3600 + 1
        ctx.outbound = build(ctx)

    await ctx.outbound.reconcile(respect_backoff=True)
    saved = ctx.store.sends.require(request.id)
    assert saved.status == 'failed' and saved.attempts == 1
    assert saved.last_error.code == 'timeout'
    assert saved.last_error.message == '发送结果超过 6 小时仍未确认（可能已送达），已停止自动查询'
    title = ctx.store.places.require("sim_qq:project-group").title
    ctx.gate.notify_owner.assert_awaited_once_with(
        "info", f"刚才发给「{title}」的消息过了 6 小时还没确认送到（可能其实已经到了），我不再查了，你方便时看一眼。",
        trace_id=request.trace_id)
    assert ctx.outbound.query_state(request) is None
    assert ctx.store.deliveries.get('dlv_send_recovered_' + request.id) is None
    previous = calls.copy()
    await ctx.outbound.reconcile(respect_backoff=True)
    assert calls == previous
    assert [method for method, _ in calls] == (['GET'] if legacy else ['GET', 'POST', 'GET', 'GET'])
    assert calls[-1][1].endswith(f'/v1/send/{request.id}')


@pytest.mark.parametrize(("mode", "whom", "code", "error", "reason"), [
    ("route", "发给「项目讨论」的", "rate_limited", "渠道限流 " + "请" * 100, "发得太频繁被限流了"),
    ("person", "发给「联系人」的", "unavailable", "发送被拒，Bearer fixture-only-token", "渠道暂时连不上"),
    ("opaque", "有条", "unavailable", "internal_error", "渠道暂时连不上"),
    ("route", "发给「项目讨论」的", "unavailable", "发送任务确认未发送", "QQ·助手没确认送达"),
])
async def test_send_failure_notification_uses_readable_target_and_short_reason(ctx, make_send, mode, whom,
                                                                          code, error, reason):
    person = Person(id="ps_notice_demo", name="联系人")
    ctx.store.persons.put(person)
    target = PersonTarget(person_id=person.id) if mode == "person" else None
    request = make_send(target=target)
    if mode == "route":
        route = "sim_qq:route-demo"
        ctx.store.places.put(PlaceCard(place_key=route, title="项目讨论", kind="group"))
        ctx.store.set_send_route(request.id, route)
    if mode == "opaque":
        place = PlaceCard(place_key="sim_qq:" + "1234abcd" * 4, title="1234abcd" * 4, kind="group")
        ctx.store.places.put(place)
        request.target = PlaceTarget(place=place.place_key)
    await ctx.outbound.failed(request, Error(code=code, message=error))
    message = f"刚才{whom}消息没发出去（{reason}），已经停了不再自动重试，要补发的话跟我说一声。"
    ctx.gate.notify_owner.assert_awaited_once_with("info", message, trace_id=request.trace_id)
    assert "fixture-only-token" not in message and "发往" not in message and "目标会话" not in message


async def test_review_overdue_queries_original_id_until_terminal(ctx, make_send, adapter):
    request = pending(ctx, make_send)
    replies = iter([httpx.Response(503, json={"code": "unavailable", "message": "needs_review: fixture",
                                              "retryable": True}),
                    httpx.Response(200, json={"state": "not_seen"}),
                    httpx.Response(200, json={"state": "sent", "channel_message_id": "resolved"})])

    def handle(req):
        assert req.method == "GET" and req.url.path.endswith(request.id)
        return next(replies)

    adapter(handle)
    await ctx.outbound.reconcile()
    ctx.clock_offset_s += 6 * 3600 + 1
    await ctx.outbound.reconcile()
    assert ctx.outbound.query_state(request)["review_overdue"]
    await ctx.outbound.reconcile()
    assert ctx.store.sends.require(request.id).status == "sent"
