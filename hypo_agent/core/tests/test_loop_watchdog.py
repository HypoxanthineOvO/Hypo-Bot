import asyncio
import faulthandler
import stat
import threading
import time

import pytest

from hypo_agent.core import create_app
from hypo_agent.core.loop_watchdog import EventLoopWatchdog


async def test_watchdog_samples_a_responsive_loop():
    watchdog = EventLoopWatchdog(asyncio.get_running_loop(), interval_s=0.01, warn_ms=500, dump_ms=1000)
    watchdog.start()
    thread = watchdog._thread
    try:
        watchdog.start()
        assert watchdog._thread is thread and thread.daemon and thread.name == "core-loop-watchdog"
        async with asyncio.timeout(2):
            while watchdog.snapshot()["max_lag_ms"] == 0:
                await asyncio.sleep(0.01)
        snapshot = watchdog.snapshot()
        assert snapshot["running"] is True
        assert snapshot["warn_count"] == snapshot["dump_count"] == 0
        assert snapshot["last_warn_at"] is snapshot["last_dump_at"] is None
    finally:
        watchdog.stop()
    assert not thread.is_alive()


async def test_watchdog_warns_and_writes_private_stack_dump(tmp_path):
    loop = asyncio.get_running_loop()
    dump_path = tmp_path / "logs" / "loop-stall.log"
    watchdog = EventLoopWatchdog(loop, interval_s=0.02, warn_ms=40, dump_ms=90, dump_path=dump_path)
    loop.call_soon_threadsafe(time.sleep, 0.18)
    watchdog.start()
    try:
        await asyncio.sleep(0)
        async with asyncio.timeout(2):
            while watchdog.snapshot()["max_lag_ms"] < 90:
                await asyncio.sleep(0.01)
    finally:
        watchdog.stop()
    snapshot = watchdog.snapshot()
    assert snapshot["warn_count"] >= 1 and snapshot["dump_count"] >= 1
    assert snapshot["last_warn_at"] and snapshot["last_dump_at"]
    assert not watchdog._thread.is_alive()
    assert stat.S_IMODE(dump_path.stat().st_mode) == 0o600
    dump = dump_path.read_text()
    assert "event loop stalled lag_ms=" in dump
    assert "(most recent call first)" in dump
    assert "loop_watchdog.py" in dump


async def test_watchdog_dumps_before_the_loop_unblocks(tmp_path, monkeypatch):
    loop = asyncio.get_running_loop()
    entered_block = threading.Event()
    release_block = threading.Event()
    dump_states = []
    dump_traceback = faulthandler.dump_traceback

    def dump_and_release(**kwargs):
        dump_states.append(entered_block.is_set())
        dump_traceback(**kwargs)
        release_block.set()

    def block():
        entered_block.set()
        try:
            assert release_block.wait(2)
        finally:
            entered_block.clear()

    monkeypatch.setattr(faulthandler, "dump_traceback", dump_and_release)
    watchdog = EventLoopWatchdog(loop, interval_s=0.02, warn_ms=40, dump_ms=90,
                                 dump_path=tmp_path / "loop-stall.log")
    loop.call_soon(block)
    watchdog.start()
    try:
        await asyncio.sleep(0)
        assert dump_states == [True]
    finally:
        watchdog.stop()


def test_stop_wakes_watchdog_with_probe_pending(monkeypatch):
    loop = asyncio.new_event_loop()
    sent = threading.Event()
    call_soon = loop.call_soon_threadsafe

    def notify_sent(callback):
        handle = call_soon(callback)
        sent.set()
        return handle

    monkeypatch.setattr(loop, "call_soon_threadsafe", notify_sent)
    watchdog = EventLoopWatchdog(loop, interval_s=0.01, warn_ms=5000, dump_ms=10000)
    watchdog.start()
    try:
        assert sent.wait(2)
        watchdog.stop(timeout=0.5)
        assert not watchdog._thread.is_alive()
    finally:
        watchdog.stop()
        loop.close()


def test_watchdog_exits_when_loop_closes_with_probe_pending(tmp_path, monkeypatch):
    loop = asyncio.new_event_loop()
    watchdog = EventLoopWatchdog(loop, interval_s=0.01, warn_ms=20, dump_ms=40,
                                 dump_path=tmp_path / "loop-stall.log")
    dumped = threading.Event()
    dump_traceback = watchdog._dump_traceback

    def notify_dump(*args):
        dump_traceback(*args)
        dumped.set()

    monkeypatch.setattr(watchdog, "_dump_traceback", notify_dump)
    watchdog.start()
    try:
        assert dumped.wait(2)
        snapshot = watchdog.snapshot()
        assert snapshot["running"]
        assert snapshot["warn_count"] == snapshot["dump_count"] == 1
        loop.close()
        watchdog._thread.join(timeout=1)
        assert watchdog.snapshot()["running"] is False
    finally:
        loop.close()
        if watchdog.snapshot()["running"]:
            watchdog.stop()


@pytest.mark.parametrize("disabled", [False, True])
async def test_app_lifespan_manages_the_watchdog(tmp_path, demo_config, adapter_mock, monkeypatch, disabled):
    monkeypatch.setenv("HYPO_CORE_DISABLE_LOOP_WATCHDOG", "1" if disabled else "0")
    app = create_app(demo_config, tmp_path)
    ctx = app.state.ctx
    await ctx.http.aclose()
    ctx.http = adapter_mock.client()
    async with app.router.lifespan_context(app):
        watchdog = ctx.loop_watchdog
        if disabled:
            assert watchdog is None
        else:
            assert watchdog.snapshot()["running"]
    if watchdog is not None:
        assert not watchdog.snapshot()["running"]
