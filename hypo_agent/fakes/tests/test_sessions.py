import pytest
from hypo_agent.fakes import FakeSessions
from hypo_agent.schema import NodeCard, Bootstrap, Delivery


@pytest.mark.asyncio
async def test_delivery_dedup_resume_repeat_missing(tmp_path):
    fake = FakeSessions("fixtures", tmp_path / "session.json")
    node = NodeCard(id="nd_test", name="主任", kind="director", scope="测试")
    bootstrap = Bootstrap(node=node)
    ref = await fake.ensure(node, bootstrap)
    delivery = Delivery(id="dlv_test", trace_id="bat_test", node_id=node.id,
                        events=[], expect="reply", reply_place="console:owner")
    await fake.submit(ref, delivery)
    await fake.submit(ref, delivery)
    assert await fake.has_delivery(ref, delivery.id) == "finished"
    events = [e async for e in fake.events(ref, 0)]
    assert [e.seq for e in events] == [1, 2]
    fake.set_mode("disconnect")
    with pytest.raises(ConnectionError):
        _ = [e async for e in fake.events(ref, 0)]
    assert [e.seq async for e in fake.events(ref, 1)] == [2]
    fake.set_mode("repeat")
    assert [e.seq async for e in fake.events(ref, 1)] == [2, 2]
    restored = FakeSessions("fixtures", tmp_path / "session.json")
    assert await restored.has_delivery(ref, delivery.id) == "finished"
    fake.set_mode("missing")
    assert await fake.status(ref) == "missing"
    rebuilt = await fake.rebuild(node, bootstrap)
    assert rebuilt != ref and await fake.status(rebuilt) == "idle"
    assert await fake.status(ref) == "missing"
