from pathlib import Path
import pytest
from hypo_agent.fakes.capabilities import FixtureTransport
from hypo_agent.schema import AgentError, CapCall, new_id


@pytest.mark.asyncio
@pytest.mark.parametrize("capability_id,label,key", [
    ("booking.lessons.list", "schedule", "lessons"),
    ("booking.lessons.create", "schedule", "lesson_id"),
    ("payments.records.query", "money", "payments"),
    ("project.sessions.recent", "project_progress", "stage"),
    ("project.files.get", "project_file", "files"),
])
async def test_all_five_samples(ctx, active_delivery, capability_id, label, key):
    node, delivery = active_delivery
    call = CapCall(id=new_id("cap"), trace_id=delivery.trace_id, dlv_id=delivery.id,
        from_node=node.id, capability_id=capability_id, args={}, status="received")
    result = await ctx.capability.call(call)
    assert result.status == "ok"
    assert key in result.result
    assert result.labels[0].info_class == label
    assert result.labels[0].node_id == node.id
    if key == "files":
        ref = ctx.store.files.require(result.result["files"][0]["id"])
        assert ref.origin == call.id and ref.labels == result.labels
        relative = Path(ref.path)
        assert not relative.is_absolute() and ".." not in relative.parts
        assert not ref.path.startswith(("files/", "/"))
        assert relative.parts[:2] == ("capability", capability_id)
        path = ctx.store.path / "files" / relative
        assert path.is_file()
        assert path.stat().st_size == ref.size
        assert ref.mime == "text/plain"
        assert "真实项目数据" in path.read_text(encoding="utf-8")
        assert (await ctx.capability.call(call)).result == result.result
        assert len(ctx.store.files.list()) == 1


@pytest.mark.asyncio
async def test_fixture_idempotency_survives_restart(ctx, tmp_path):
    root = ctx.config.current.runtime.fixtures_dir
    first = FixtureTransport(root, tmp_path)
    cap = ctx.capability.capability("booking.lessons.create")
    result = await first.call(cap, "cap_fixture", {"at": "周三"})
    restarted = FixtureTransport(root, tmp_path)
    assert await restarted.query("cap_fixture") == result
    assert await restarted.call(cap, "cap_fixture", {"at": "周三"}) == result
    with pytest.raises(AgentError, match="参数不一致"):
        await restarted.call(cap, "cap_fixture", {"at": "周四"})


@pytest.mark.asyncio
async def test_fixture_blocks_path_escape(ctx):
    transport = FixtureTransport(ctx.config.current.runtime.fixtures_dir)
    cap = ctx.capability.capability("booking.lessons.list").model_copy(deep=True)
    cap.transport.endpoint = "../judge.yaml"
    with pytest.raises(AgentError, match="目录之外"):
        await transport.call(cap, "cap_escape", {})
