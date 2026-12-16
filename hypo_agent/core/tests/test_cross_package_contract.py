import inspect
import pytest
from hypo_agent.core import Context, GatePort, CapabilityPort
from hypo_agent.schema import Ask, AskContext, Event, now


def test_new_protocol_signatures():
    assert hasattr(GatePort, "expire") and hasattr(GatePort, "flush_digest")
    assert hasattr(GatePort, "resolve_target") and hasattr(CapabilityPort, "resume")
    signature = inspect.signature(GatePort.notify_owner)
    assert signature.parameters["topic"].kind == inspect.Parameter.KEYWORD_ONLY
    assert signature.parameters["trace_id"].default == "system"
    ask = inspect.signature(GatePort.ask)
    assert ask.parameters["ask_id"].kind == inspect.Parameter.KEYWORD_ONLY
    assert ask.parameters["ask_id"].default is None and ask.parameters["notify"].default is True
    assert hasattr(GatePort, "send_ask_notice")


@pytest.mark.asyncio
async def test_context_registries_are_local_and_preserve_hook_order(adapter_mock):
    async with adapter_mock.client() as http:
        # 只测公共注册容器，不装配或调用业务包自己的 handler/hook。
        ctx = Context(object(), object(), http)
        other = Context(ctx.store, ctx.config, http)
        event = Event(id="evt_test", kind="timer", dedup_key="sched:test", bat_id="bat_test",
            occurred_at=now(), received_at=now(), payload={"to": "core", "type": "digest"})
        ask = Ask(id="ask_test", code=1, trace_id="bat_test", from_node="core", question="测试请示",
            context=AskContext(who="本人", where="测试", quote="测试原话", guess="测试判断"),
            options=["同意", "拒绝"], urgency="now", expires_at=now())
        order = []
        async def handler(received):
            assert received is event
            order.append("core")
        async def first(received):
            assert received is ask
            order.append("first")
        async def second(received):
            assert received is ask
            order.append("second")
        ctx.core_handlers["digest"] = handler
        ctx.ask_hooks.extend([first, second])
        assert not other.core_handlers and not other.ask_hooks
        await ctx.core_handlers["digest"](event)
        for hook in ctx.ask_hooks:
            await hook(ask)
        assert order == ["core", "first", "second"]
