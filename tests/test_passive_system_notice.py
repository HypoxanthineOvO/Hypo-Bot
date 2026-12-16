import asyncio
import hashlib
import json
from unittest.mock import AsyncMock, Mock

import pytest

from adapters.qq.config import ChannelBinding
from adapters.qq.mapping import to_raw_event
from hypo_agent import followup
from hypo_agent.inbox.attachments import fingerprint
from hypo_agent.schema import Content, Event, Place, RawEvent, Sender, ToolInvocation, new_id, now
from hypo_agent.switchboard.processing import pipeline
from hypo_agent.switchboard.tagging import passive_system_batch
from hypo_agent.switchboard.tests.helpers import mock_effects, pump


CHANNEL = "sim_qq"
GROUP = "project-group"
PLACE_KEY = f"{CHANNEL}:{GROUP}"
FILENAME = "示例项目归档-20261122.zip"
NOTICE = f"[系统提示：对方已接收文件 {FILENAME}]"
REASON = "系统提示，仅记录不打扰"


def qq_raw(ctx, **message):
    channel = next(channel for channel in ctx.config.current.channels.channels if channel.id == CHANNEL)
    binding = ChannelBinding(channel_id=CHANNEL, account="local")
    payload = {"id": "qq-message", "conversationId": GROUP, "senderId": "junior-qq",
               "timestamp": ctx.now().isoformat(), "direction": "in", **message}
    return to_raw_event(binding, channel, payload, place_title="项目群", sender_name="QQ", place_kind="group")


def receipt(ctx, filename=FILENAME):
    return qq_raw(ctx, kind="system", direction="system",
                  metadata={"segments": [{"rawType": 8, "mediaSubtype": 10, "name": filename}]})


def human(ctx, text, *, channel=CHANNEL, place=GROUP, from_self=False):
    return RawEvent(dedup_key=f"{channel}:{new_id('evt')}", occurred_at=ctx.now(),
        seen_from="owner" if from_self else "assistant", from_self=from_self,
        place=Place(id=place, kind="group" if place == GROUP else "direct", title="测试场所"),
        sender=Sender(account="owner-wx" if from_self else "junior-qq", display_name="测试发言人"),
        content=[Content(type="text", text=text)])


async def close_and_process(ctx, event):
    batch = ctx.store.batches.require(event.bat_id)
    if batch.status == "open":
        ctx.switchboard.close(batch, "window")
    return await pump(ctx, ctx.store.batches.require(batch.id))


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", [FILENAME, "[[终版]].zip", "[]"])
async def test_passive_receipt_skips_effects_and_stays_in_context(
        ctx, monkeypatch, adapter_mock, active_delivery, filename):
    judge_many = AsyncMock(wraps=ctx.judge.judge_many)
    judge = AsyncMock(wraps=ctx.judge.judge)
    notify = AsyncMock(wraps=ctx.gate.notify_owner)
    consider = Mock(wraps=followup.consider)
    monkeypatch.setattr(ctx.judge, "judge_many", judge_many)
    monkeypatch.setattr(ctx.judge, "judge", judge)
    monkeypatch.setattr(ctx.gate, "notify_owner", notify)
    monkeypatch.setattr(followup, "consider", consider)
    monkeypatch.setattr(ctx.runtime.backend, "script", lambda *_: [])

    raw = RawEvent.model_validate_json(receipt(ctx, filename).model_dump_json())
    assert raw.passive_system is True
    notice, = await ctx.inbox.accept(CHANNEL, [raw])
    assert notice.passive_system is True
    batch = await close_and_process(ctx, notice)
    await pipeline(ctx, batch)

    expected_text = f"[系统提示：对方已接收文件 {filename}]"
    assert (batch.status, batch.stage, batch.tags.route.action, batch.tags.route.reason) == (
        "done", "B4", "record_only", REASON)
    persisted = ctx.store.events.require(notice.id)
    assert persisted.passive_system is True
    assert persisted.disposition == "accepted" and persisted.content[0].text == expected_text
    route, = ctx.store.journal.list(trace_id=batch.id, module="B4", action="route")
    assert (route.summary, route.outcome, route.detail) == (REASON, "skipped", {"attention": "passive_system"})
    assert not ctx.store.journal.list(trace_id=batch.id, module="B2")
    judge_many.assert_not_awaited()
    judge.assert_not_awaited()
    notify.assert_not_awaited()
    consider.assert_not_called()
    assert ctx.store.deliveries.list(trace_id=batch.id) == []
    assert ctx.store.sends.list(trace_id=batch.id) == []
    assert not adapter_mock.sent

    ctx.clock_offset_s += 1
    next_event, = await ctx.inbox.accept(CHANNEL, [human(ctx, "GPU 进展")])
    history, = ctx.store.place_timeline_before(PLACE_KEY, anchor=next_event)
    found, = ctx.store.search_timeline(place_key=PLACE_KEY, query=filename)
    assert (history.evt_id, history.text) == (found.evt_id, found.text) == (notice.id, expected_text)

    await close_and_process(ctx, next_event)
    await asyncio.gather(*ctx.runtime.workers.values())
    delivery, = ctx.store.deliveries.list(trace_id=next_event.bat_id)
    recent, = delivery.context.recent_messages
    assert (recent.evt_id, recent.text) == (notice.id, expected_text)

    node, active = active_delivery
    result = await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=active.id, tool_call_id=new_id("evt"),
        name="context.messages", arguments={"place_key": PLACE_KEY, "query": filename}))
    item, = result["items"]
    assert (item["evt_id"], item["text"]) == (notice.id, expected_text)


@pytest.mark.asyncio
async def test_mixed_batch_runs_normal_judgment_with_both_messages(ctx, monkeypatch):
    mock_effects(ctx)
    calls = AsyncMock(wraps=ctx.judge.judge_many)
    monkeypatch.setattr(ctx.judge, "judge_many", calls)

    text = "收到啦谢谢"
    notice, message = await ctx.inbox.accept(CHANNEL, [receipt(ctx), human(ctx, text)])
    assert notice.bat_id == message.bat_id
    assert not passive_system_batch(ctx, [notice, message])
    batch = await close_and_process(ctx, message)

    assert batch.event_ids == [notice.id, message.id]
    calls.assert_awaited()
    assert calls.await_args_list[0].args[1]["text"] == f"{NOTICE}\n{text}"
    assert batch.stage == "B4" and batch.tags.route.reason != REASON
    assert ctx.store.journal.list(trace_id=batch.id, module="B2")


@pytest.mark.asyncio
async def test_owner_account_self_message_is_recognized_even_with_an_unregistered_uid(ctx, monkeypatch):
    mock_effects(ctx)
    calls = AsyncMock(wraps=ctx.judge.judge_many)
    monkeypatch.setattr(ctx.judge, "judge_many", calls)
    channel = "sim_wechat_owner"
    raw = human(ctx, "[系统提示：这是我输入的]", channel=channel, from_self=True)
    raw.sender.account = "u_unregistered_owner"
    event, = await ctx.inbox.accept(channel, [raw])
    assert event.disposition == "accepted" and not passive_system_batch(ctx, [event])
    batch = await close_and_process(ctx, event)
    calls.assert_awaited()
    assert batch.stage == "B4" and batch.tags.route.reason != REASON
    assert batch.tags.from_owner


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["[撤回了一条消息]", "[系统提示：明早9点交材料]"])
async def test_external_notice_lookalike_runs_normal_judgment(ctx, monkeypatch, text):
    mock_effects(ctx)
    calls = AsyncMock(wraps=ctx.judge.judge_many)
    monkeypatch.setattr(ctx.judge, "judge_many", calls)

    raw = qq_raw(ctx, kind="text", text=text, metadata={"segments": [{"rawType": 1, "text": text}]})
    assert raw.passive_system is False and raw.content[0].text == text
    event, = await ctx.inbox.accept(CHANNEL, [raw])
    assert event.passive_system is False and not passive_system_batch(ctx, [event])
    batch = await close_and_process(ctx, event)

    calls.assert_awaited()
    assert calls.await_args_list[0].args[1]["text"] == text
    assert batch.stage == "B4" and batch.tags.route.reason != REASON


def test_only_unaddressed_incoming_messages_with_the_flag_are_passive(ctx):
    at = now()
    notice = Event(id="evt_notice", kind="message", dedup_key="qq:1", occurred_at=at, received_at=at,
                   bat_id="bat_notice", channel_id=CHANNEL, seen_from="assistant", passive_system=True,
                   content=[Content(type="text", text="有附件")])
    assert not passive_system_batch(ctx, [])
    assert passive_system_batch(ctx, [notice, notice])
    direct = notice.model_copy(update={"place": Place(id="peer", kind="direct", title="私聊")})
    assert passive_system_batch(ctx, [direct])

    owner = ctx.owner()
    account = owner.accounts[0]
    for changes in [
        {"kind": "system"}, {"passive_system": False}, {"from_self": True},
        {"mentions_owner": True}, {"mentions_assistant": True},
        {"content": [Content(type="text", text=f"{owner.name}请看")]},
        {"channel_id": account.channel_id, "sender": Sender(account=account.account, display_name=owner.name)},
    ]:
        assert not passive_system_batch(ctx, [notice, notice.model_copy(update=changes)]), changes


def test_legacy_payload_preserves_wire_and_fingerprint_and_old_rows_default_to_false():
    wire = {"dedup_key": "qq:1", "occurred_at": "2026-11-22T01:00:00Z",
            "seen_from": "owner", "from_self": False,
            "place": {"id": "group:test", "kind": "group", "title": "测试群"},
            "sender": {"account": "peer", "display_name": "发言人"},
            "content": [{"type": "text", "text": "[撤回了一条消息]"}],
            "mentions_assistant": False, "reply_to": None}
    raw = RawEvent.model_validate(wire)
    assert raw.model_dump(mode="json") == wire
    canonical = json.dumps(wire, sort_keys=True, ensure_ascii=False)
    assert fingerprint(raw) == hashlib.sha256(canonical.encode()).hexdigest()

    row = {**wire, "id": "evt_legacy", "kind": "message", "received_at": wire["occurred_at"], "bat_id": "bat_legacy"}
    assert Event.model_validate_json(json.dumps(row)).passive_system is False
