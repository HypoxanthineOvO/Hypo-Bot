import pytest
from unittest.mock import AsyncMock
from hypo_agent.schema import *
from hypo_agent.schema.journal_details import GateDetail
from hypo_agent.gate.tests.test_recipient_v15 import group_context, delivery


@pytest.mark.asyncio
@pytest.mark.parametrize("action,decision", [("rebalance", "allow"), ("clean_cache", "allow"), ("delete_own_path", "ask_owner")])
async def test_free_storage_maintenance_still_asks_before_deletion(group_context, action, decision):
    ctx, node = group_context
    origin = delivery(ctx, node)
    cap = next(cap for cap in ctx.capability.list() if cap.id == "project.sessions.recent").model_copy(deep=True)
    cap.id = "ops.storage.maintain"
    cap.gate = "free"
    cap.allow = {"action": action}
    call = CapCall(id=new_id("cap"), trace_id=origin.trace_id, dlv_id=origin.id, from_node=node.id,
        capability_id=cap.id, args={"action": action}, status="received")
    ctx.store.cap_calls.put(call)
    await ctx.gate.check_capability(call, cap)
    entry = next(entry for entry in ctx.store.journal.list(limit=None) if entry.module == "E1" and entry.refs.cap_id == call.id)
    assert GateDetail.model_validate(entry.detail).decision == decision


@pytest.mark.asyncio
@pytest.mark.parametrize("case,decision", [("read", "allow"), ("ask", "ask_owner"),
    ("within_allow", "allow"), ("outside_allow", "ask_owner"), ("dry_run", "dry_run")])
async def test_capability_gate_detail_records_authorization_without_fictional_recipient_grades(group_context, case, decision):
    ctx, node = group_context
    origin = delivery(ctx, node)
    cap = next(cap for cap in ctx.capability.list() if cap.id == "project.sessions.recent")
    cap.gate = "free" if case == "read" else "ask"
    if case == "dry_run":
        cap.effect = "act"
        ctx.config.current.gate.dry_run = True
    if case in ("within_allow", "outside_allow"):
        cap.allow = {"project": "GPU"}
    args = {"project": "GPU"}
    if case == "outside_allow":
        args["unlisted"] = True
    call = CapCall(id=new_id("cap"), trace_id=origin.trace_id, dlv_id=origin.id, from_node=node.id,
        capability_id=cap.id, args=args, status="received")
    ctx.store.cap_calls.put(call)
    await ctx.gate.check_capability(call, cap)
    entry = next(entry for entry in ctx.store.journal.list(limit=None) if entry.module == "E1" and entry.refs.cap_id == call.id)
    detail = GateDetail.model_validate(entry.detail)
    assert detail.recipient is None and detail.checks == [] and detail.decision == decision
    check = detail.capability_check
    assert check.capability.id == cap.id and check.capability.name == cap.title
    assert check.effect == cap.effect and check.gate == cap.gate
    assert check.dry_run == (case == "dry_run")
    assert check.allow_matched == (None if case in ("read", "dry_run") else case == "within_allow")
    assert check.args_outside_allow == (["unlisted"] if case == "outside_allow" else ["project"] if case == "ask" else [])
    assert all(item.sources == ["capability_result"] for item in detail.labels)


@pytest.mark.asyncio
@pytest.mark.parametrize("choice,decision,approved", [("同意", "allow", True), ("拒绝", "block", False)])
async def test_capability_owner_approval_is_recorded_with_initial_policy_snapshot(group_context, choice, decision, approved):
    ctx, node = group_context
    ctx.runtime.deliver = AsyncMock(side_effect=lambda item: item)
    cap = next(cap for cap in ctx.capability.list() if cap.id == "project.sessions.recent")
    cap.gate = "ask"
    origin = delivery(ctx, node)
    call = await ctx.capability.call(CapCall(id=new_id("cap"), trace_id=origin.trace_id, dlv_id=origin.id,
        from_node=node.id, capability_id=cap.id, args={}, status="received"))
    ask = ctx.gate.blocking_ask("cap_id", call.id)
    cap.gate = "free"
    await ctx.gate.answer(ask.id, choice, None, "console")
    entry = next(entry for entry in reversed(ctx.store.journal.list(limit=None))
        if entry.module == "E2" and entry.refs.cap_id == call.id)
    detail = GateDetail.model_validate(entry.detail)
    assert detail.decision == decision and detail.capability_check.owner_approved is approved
    assert detail.capability_check.gate == "ask" and detail.capability_check.allow_matched is False
    assert detail.checks == [] and "本人" in detail.reason
