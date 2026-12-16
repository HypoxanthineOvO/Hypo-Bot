"""调用的时间属于开始时刻；结果落盘时再补上实际耗时。"""
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter
from hypo_agent.schema import new_id, ToolCallDetail

_CALL = ContextVar("tool_call_timing", default=None)


@contextmanager
def call_timing(ctx):
    token = _CALL.set((ctx.now(), perf_counter(), new_id("jr")))
    try:
        yield
    finally:
        _CALL.reset(token)


def record(ctx, trace_id, summary, *, module, **kwargs):
    span = _CALL.get()
    elapsed = max(0, (perf_counter() - span[1]) * 1000) if span else 0
    detail = ToolCallDetail(**kwargs.pop("detail"), latency_ms=elapsed)
    entry = ctx.entry(trace_id, module, "tool_call", summary, duration_ms=elapsed,
                      detail=detail.model_dump(mode="json"), **kwargs)
    if span:
        entry.at, entry.id = span[0], span[2]
    ctx.store.journal.put(entry)
    return entry
