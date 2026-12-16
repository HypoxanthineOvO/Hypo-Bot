from datetime import datetime, timedelta, timezone
import json
from unittest.mock import AsyncMock

import pytest

from hypo_agent.gate.peer_quota import (
    consume_image_quota, get_image_usage, resolve_requester_key,
)
from hypo_agent.runtime.context_inject import requester_trust, with_delivery_facts
from hypo_agent.schema import AgentError, Delivery, Event, FileRef, Person, ToolInvocation, new_id
from hypo_agent.switchboard.commentary import owner_private_place


def deliver(ctx, *, account="peer-account", channel="sim_qq"):
    trace = new_id("bat")
    event = Event(id=new_id("evt"), bat_id=trace, kind="message", dedup_key=trace,
                  channel_id=channel, seen_from="assistant", from_self=False,
                  sender={"account": account, "display_name": "群友"},
                  occurred_at=ctx.now(), received_at=ctx.now(),
                  place={"id": "project-group", "kind": "group", "title": "项目群"})
    return ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=trace, node_id=ctx.nodes.director().id,
        events=[event], expect="reply", reply_place="sim_qq:project-group", status="submitted"))


def test_daily_image_limit_resets_at_shanghai_midnight_and_is_per_requester(ctx):
    before = datetime(2026, 11, 27, 15, 59, tzinfo=timezone.utc)
    after = before + timedelta(minutes=1)
    requester = "person:peer"
    for count in range(1, 4):
        assert consume_image_quota(ctx, requester, before) == (True, count, 3)
    assert consume_image_quota(ctx, requester, before) == (False, 3, 3)
    assert get_image_usage(ctx, "person:other", before) == (0, 3)
    assert ctx.store.db.execute("SELECT value FROM meta WHERE key=?",
        ("peer_quota:image:2026-11-27:person:peer",)).fetchone() == ("3",)
    assert get_image_usage(ctx, requester, after) == (0, 3)
    assert consume_image_quota(ctx, requester, after) == (True, 1, 3)
    assert consume_image_quota(ctx, None, before) == (True, 0, 3)


def test_identity_and_quota_facts_follow_origin_and_share_known_person_across_channels(ctx):
    first = deliver(ctx)
    assert resolve_requester_key(ctx, first) == "sim_qq:peer-account"
    known = ctx.store.persons.put(Person(id="ps_peer_quota", name="群友", confirmed_by_owner=True, accounts=[
        {"channel_id": "sim_qq", "account": "peer-account"},
        {"channel_id": "sim_wechat", "account": "peer-wechat"},
    ]))
    ctx.config.current.gate.trusted_requesters = [known.id]
    key = f"person:{known.id}"
    assert resolve_requester_key(ctx, first) == key
    origin = deliver(ctx, account="peer-wechat", channel="sim_wechat")
    followup = Delivery(id=new_id("dlv"), trace_id=origin.trace_id, node_id=origin.node_id,
                        events=[], expect="note", origin_dlv_id=origin.id, reply_place="console:owner")
    assert resolve_requester_key(ctx, followup) == key
    consume_image_quota(ctx, key)
    for node in (ctx.nodes.director(), ctx.nodes.director().model_copy(update={"kind": "chat"})):
        facts = with_delivery_facts(ctx, node, followup).facts
        assert facts["requester_trust"] == "trusted"
        assert facts["peer_quota"] == {
            "image_used_today": 1, "image_daily_limit": 3, "image_remaining": 2,
        }
    owner = deliver(ctx, account="owner-qq")
    assert resolve_requester_key(ctx, owner) is None
    assert "peer_quota" not in with_delivery_facts(ctx, ctx.nodes.director(), owner).facts


@pytest.mark.parametrize("entry,confirmed,expected", [
    ("群友", None, "unknown"),
    ("群友", True, "unknown"),
    ("档案姓名", False, "unknown"),
    ("档案姓名", True, "trusted"),
    ("ps_peer", False, "unknown"),
    (" PS_PEER ", True, "trusted"),
    (" SIM_QQ:PEER-ACCOUNT ", None, "trusted"),
])
def test_trusted_requester_matches_verified_identity(ctx, entry, confirmed, expected):
    if confirmed is not None:
        ctx.store.persons.put(Person(id="ps_peer", name="档案姓名", confirmed_by_owner=confirmed,
                                   accounts=[{"channel_id": "sim_qq", "account": "peer-account"}]))
    ctx.config.current.gate.trusted_requesters = [entry]
    assert requester_trust(ctx, deliver(ctx)) == expected


def test_retry_rechecks_requester_trust_from_older_context_snapshot(ctx):
    delivery = deliver(ctx)
    ctx.config.current.gate.trusted_requesters = ["群友"]
    ctx.store.db.execute("INSERT INTO meta VALUES (?, ?)", (f"ctx_delivery:{delivery.id}", json.dumps({
        "ref": "older-session", "advances": {}, "proactive_facts": {"requester_trust": "trusted"},
    })))
    assert with_delivery_facts(ctx, ctx.nodes.director(), delivery).facts["requester_trust"] == "unknown"


async def send(ctx, delivery, call_id, content, *, target=None, kind="file"):
    return await ctx.tools.invoke(delivery.node_id, ToolInvocation(dlv_id=delivery.id,
        tool_call_id=call_id, name="outbox.send", arguments={
            "kind": kind, "target": target or {"place": "sim_qq:project-group"}, "content": content,
        }))


async def test_outbox_charges_each_image_before_gate_and_rolls_back_over_limit_bundle(ctx, tmp_path, monkeypatch):
    peer = deliver(ctx)
    requester = resolve_requester_key(ctx, peer)
    path = tmp_path / "drawing.WeBP"
    path.write_bytes(b"test image")
    local_image = {"type": "file", "local_path": str(path)}
    ctx.store.files.put(FileRef(id="fil_registered_image", path="fixture.bin", name="fixture.bin",
                               mime="image/png", size=0, origin=peer.id))
    registered = {"type": "file", "file_id": "fil_registered_image"}
    gate_usage = []

    async def gate_submit(request):
        assert ctx.store.depth == 0
        gate_usage.append(get_image_usage(ctx, requester)[0])
        return request.model_copy(update={"status": "sent"})

    submit = AsyncMock(side_effect=gate_submit)
    monkeypatch.setattr(ctx.gate, "submit", submit)
    await send(ctx, peer, "first", [local_image, registered], kind="say")
    rejected = tmp_path / "rejected.png"
    rejected.write_bytes(b"test rejected image")
    with pytest.raises(AgentError) as exc:
        await send(ctx, peer, "over_limit_bundle", [{"type": "file", "local_path": str(rejected)}, registered])
    assert exc.value.error.code == "rate_limited"
    assert exc.value.error.message == "这位群友今天的生图额度（每天 3 张）已用完，明天再试吧"
    assert not list((ctx.store.path / "files").glob("*rejected.png"))
    assert get_image_usage(ctx, requester) == (2, 3)
    await send(ctx, peer, "third", [registered])
    with pytest.raises(AgentError, match="额度"):
        await send(ctx, deliver(ctx), "fourth", [registered])
    assert gate_usage == [2, 3]

    await send(ctx, deliver(ctx, account="owner-qq"), "owner_origin", [registered] * 4)
    await send(ctx, peer, "text", [{"type": "text", "text": "测试"}], kind="say")
    await send(ctx, deliver(ctx, account="other-account"), "other_person", [registered])
    assert gate_usage == [2, 3, 3, 3, 3]


@pytest.mark.parametrize("kind,owner_tier", [("file", None), ("file", "info"), ("notify_owner", "info")])
async def test_peer_image_quota_applies_to_owner_destinations(ctx, monkeypatch, kind, owner_tier):
    peer = deliver(ctx)
    requester = resolve_requester_key(ctx, peer)
    target = {"owner_tier": owner_tier} if owner_tier else {"place": owner_private_place(ctx)}
    ctx.store.files.put(FileRef(id="fil_owner_image", path="fixture.png", name="fixture.png",
                               mime="image/png", size=0, origin=peer.id))
    image = {"type": "file", "file_id": "fil_owner_image"}
    submit = AsyncMock(side_effect=lambda request: request.model_copy(update={"status": "sent"}))
    monkeypatch.setattr(ctx.gate, "submit", submit)

    await send(ctx, peer, "first_three", [image] * 3, target=target, kind=kind)
    assert get_image_usage(ctx, requester) == (3, 3)
    with pytest.raises(AgentError, match="额度"):
        await send(ctx, peer, "fourth", [image], target=target, kind=kind)
    assert submit.await_count == 1


async def test_outbox_retry_does_not_consume_the_same_image_twice(ctx, monkeypatch):
    peer = deliver(ctx)
    requester = resolve_requester_key(ctx, peer)
    ctx.store.files.put(FileRef(id="fil_retry_image", path="fixture.png", name="fixture.png",
                               mime="image/png", size=0, origin=peer.id))
    content = [{"type": "file", "file_id": "fil_retry_image"}]
    attempts = 0

    async def gate_submit(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionError("模拟暂时无法提交")
        return ctx.store.sends.put(request.model_copy(update={"status": "sent"}))

    monkeypatch.setattr(ctx.gate, "submit", gate_submit)
    with pytest.raises(AgentError) as exc:
        await send(ctx, peer, "retry", content)
    assert exc.value.error.retryable
    assert get_image_usage(ctx, requester) == (1, 3)
    assert (await send(ctx, peer, "retry", content))["status"] == "sent"
    assert get_image_usage(ctx, requester) == (1, 3)
    assert attempts == 2
