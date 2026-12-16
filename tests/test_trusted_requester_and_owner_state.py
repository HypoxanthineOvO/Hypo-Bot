from datetime import timedelta
import json

import pytest

from hypo_agent.core.owner_state import OWNER_STATE_KEY
from hypo_agent.runtime.context_inject import requester_trust, with_delivery_facts
from hypo_agent.schema import Delivery, Event, Person, TaskBlock, new_id
from hypo_agent.switchboard.state import empty_tags, initial_tags


def message(ctx, *, channel="sim_wechat", account="friend-42", name="熟悉的显示名", seen_from="assistant",
            from_self=False):
    return Event(id=new_id("evt"), bat_id=new_id("bat"), kind="message", dedup_key=new_id("evt"),
                 channel_id=channel, occurred_at=ctx.now(), received_at=ctx.now(), seen_from=seen_from,
                 from_self=from_self, sender={"account": account, "display_name": name},
                 place={"id": "direct", "kind": "direct", "title": "私聊"},
                 content=[{"type": "text", "text": "把这件事加到待办。"}])


def delivery_for(ctx, event):
    return Delivery(id=new_id("dlv"), trace_id=event.bat_id, node_id=ctx.nodes.director().id, events=[event],
                    expect="reply", reply_place="sim_wechat:direct", status="submitted")


@pytest.mark.parametrize(("entry", "confirmed", "expected"), [
    (" PERSON_KNOWN ", True, "trusted"), (" 真实显示名 ", True, "trusted"),
    (" PERSON_KNOWN ", False, "unknown"), (" 真实显示名 ", False, "unknown"),
    (" 熟悉的显示名 ", True, "unknown"), (" SIM_WECHAT:FRIEND-42 ", False, "trusted"),
])
def test_trust_matches_normalized_confirmed_identity_or_channel_account(ctx, entry, confirmed, expected):
    ctx.store.persons.put(Person(id="person_known", name="真实显示名", confirmed_by_owner=confirmed,
                                 accounts=[{"channel_id": "sim_wechat", "account": "friend-42"}]))
    ctx.config.current.gate.trusted_requesters = [entry]
    delivery = delivery_for(ctx, message(ctx))
    assert requester_trust(ctx, delivery) == expected
    ctx.config.current.gate.trusted_requesters = []
    assert requester_trust(ctx, delivery) == "unknown"


def test_owner_and_fresh_state_are_serialized_in_existing_delivery_facts(ctx):
    owner = message(ctx, channel="sim_wechat_owner", seen_from="owner", from_self=True)
    delivery = delivery_for(ctx, owner)
    delivery.facts = {"handoff_reason": "交接说明"}
    node = ctx.nodes.director()
    for age, has_state in ((timedelta(minutes=15), True), (timedelta(hours=4), False),
                           (timedelta(seconds=-3), False)):
        state = {"mode": "working", "focus": "做回验", "evidence": ["internal"],
                 "updated_at": (ctx.now() - age).isoformat()}
        ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (OWNER_STATE_KEY, json.dumps(state)))
        wire = with_delivery_facts(ctx, node, delivery).model_dump(mode="json")["facts"]
        assert wire["requester_trust"] == "owner" and wire["handoff_reason"] == "交接说明"
        assert ("owner_state" in wire) is has_state
        if has_state:
            assert wire["owner_state"] == {key: state[key] for key in ("mode", "focus", "updated_at")}
    assert delivery.facts == {"handoff_reason": "交接说明"}


@pytest.mark.parametrize("trust", ["trusted", "owner", "unknown"])
def test_handoff_chain_uses_nearest_message_delivery_trust(ctx, trust):
    ctx.config.current.gate.trusted_requesters = ["sim_wechat:friend-42"] if trust == "trusted" else []
    event = message(ctx, channel="sim_wechat_owner", seen_from="owner", from_self=True) if trust == "owner" else message(ctx)
    source = delivery_for(ctx, event)
    ctx.store.deliveries.put(source)
    node = ctx.nodes.director()
    bridge = Delivery(id=new_id("dlv"), trace_id=source.trace_id, node_id=node.id,
                      events=[], origin_dlv_id=source.id, expect="note")
    ctx.store.deliveries.put(bridge)
    handoff = Delivery(id=new_id("dlv"), trace_id=source.trace_id, node_id=node.id, tags=empty_tags(),
                       events=[], origin_dlv_id=bridge.id, expect="task", reply_place="console:owner")
    handoff.tags.from_owner = True
    assert requester_trust(ctx, handoff) == trust
    assert with_delivery_facts(ctx, node, handoff).facts["requester_trust"] == trust


def test_handoff_cycle_uses_owner_tag_only_in_owner_place(ctx):
    node = ctx.nodes.director()
    handoff = Delivery(id=new_id("dlv"), trace_id="system", node_id=node.id, tags=empty_tags(),
                       events=[], expect="task", reply_place="console:owner")
    handoff.origin_dlv_id = handoff.id
    handoff.tags.from_owner = True
    ctx.store.deliveries.put(handoff)
    assert requester_trust(ctx, handoff) == "owner"
    handoff.reply_place = "sim_qq:project-group"
    assert requester_trust(ctx, handoff) == "unknown"


@pytest.mark.parametrize("trust", ["owner", "trusted", "unknown"])
async def test_worker_uses_existing_write_phase_for_authorized_shared_config(ctx, trust):
    from hypo_agent.config.runtime import Machine
    from hypo_agent.runtime.worker.manager import WorkerManager
    from hypo_agent.runtime.worker.models import ProposedAction, WorkerRunResult
    from hypo_agent.schema import Executor, WorkerSpawnArgs

    class Codex:
        sandboxes = []

        async def run(self, *, prompt, sandbox, **_kwargs):
            self.sandboxes.append(sandbox)
            if len(self.sandboxes) == 1:
                return WorkerRunResult(driver="codex", status="needs_approval", summary="发现可逆配置变更",
                    proposed_action=ProposedAction(action_kind="config_change", subject="新增测试配置",
                                                    after="已添加测试条目",
                                                    command_or_plan="备份配置、添加条目并回验"))
            assert "备份配置、添加条目并回验" in prompt
            return WorkerRunResult(driver="codex", status="done", summary="已回验")

    ctx.config.current.executors.machines = [Machine(machine="test-device", drivers=["codex"])]
    if trust == "trusted":
        ctx.config.current.gate.trusted_requesters = ["sim_wechat:friend-42"]
    manager = WorkerManager(ctx, codex_driver=Codex())
    ctx.worker_manager = manager
    ctx.ask_hooks.append(manager.on_ask_answered)
    event = (message(ctx, channel="console", account="console-owner", name="本人", seen_from="owner", from_self=True)
             if trust == "owner" else message(ctx))
    delivery = delivery_for(ctx, event)
    delivery.tags = initial_tags(ctx, event)
    if trust == "owner":
        delivery.reply_place = "console:owner"
    assert requester_trust(ctx, delivery) == trust
    ctx.store.deliveries.put(delivery)
    result = await manager.spawn(ctx.nodes.director(), delivery, WorkerSpawnArgs(
        title="共用配置", brief="增加测试条目", executor=Executor(kind="codex", mode="propose_fix")), new_id("tsk"))
    task = await manager.wait_task(result.tsk_id)
    asks = ctx.store.asks.list(status="open", trace_id=task.trace_id)
    if trust == "owner":
        assert task.status == "done" and asks == []
        assert manager.codex.sandboxes == ["read-only", "workspace-write"]
    else:
        assert task.status == "waiting_owner" and manager.codex.sandboxes == ["read-only"]
        ask, = asks
        assert ask.blocks == TaskBlock(tsk_id=task.id, action_kind="config_change")
        assert ask.change.after == "已添加测试条目\n备份配置、添加条目并回验"
        await ctx.gate.answer(ask.id, "同意", None, "console")
        assert (await manager.wait_task(task.id)).status == "done"
        assert manager.codex.sandboxes == ["read-only", "danger-full-access"]
    await ctx.runtime.stop()
