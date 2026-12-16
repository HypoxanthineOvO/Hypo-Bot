import asyncio
import faulthandler
import logging
import math
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path


logger = logging.getLogger(__name__)


class EventLoopWatchdog:
    def __init__(
        self, loop: asyncio.AbstractEventLoop, *, interval_s: float | None = None,
        warn_ms: float | None = None, dump_ms: float | None = None,
        warn_cooldown_s: float = 30.0, dump_cooldown_s: float = 60.0,
        dump_path: Path | None = None,
    ):
        self._loop = loop
        self._interval_s = (
            float(os.getenv("HYPO_CORE_LOOP_WATCHDOG_INTERVAL_S", "1.0")) if interval_s is None else interval_s
        )
        self._warn_ms = float(os.getenv("HYPO_CORE_LOOP_WATCHDOG_WARN_MS", "500.0")) if warn_ms is None else warn_ms
        self._dump_ms = float(os.getenv("HYPO_CORE_LOOP_WATCHDOG_DUMP_MS", "5000.0")) if dump_ms is None else dump_ms
        self._warn_cooldown_s = warn_cooldown_s
        self._dump_cooldown_s = dump_cooldown_s
        if not math.isfinite(self._interval_s) or self._interval_s <= 0:
            raise ValueError("watchdog interval must be finite and positive")
        for value in (self._warn_ms, self._dump_ms, warn_cooldown_s, dump_cooldown_s):
            if not math.isfinite(value) or value < 0:
                raise ValueError("watchdog thresholds and cooldowns must be finite and non-negative")

        self._dump_path = dump_path
        self._condition = threading.Condition()
        self._stop_requested = False
        self._thread: threading.Thread | None = None
        self._last_lag_ms = 0.0
        self._max_lag_ms = 0.0
        self._warn_count = 0
        self._dump_count = 0
        self._last_warn_at: str | None = None
        self._last_dump_at: str | None = None
        self._next_warn_at = 0.0
        self._next_dump_at = 0.0

    def start(self):
        with self._condition:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_requested = False
            self._thread = threading.Thread(target=self._run, name="core-loop-watchdog", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 2.0):
        with self._condition:
            self._stop_requested = True
            self._condition.notify_all()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def snapshot(self) -> dict:
        with self._condition:
            return {
                "running": self._thread is not None and self._thread.is_alive(),
                "last_lag_ms": self._last_lag_ms,
                "max_lag_ms": self._max_lag_ms,
                "warn_count": self._warn_count,
                "dump_count": self._dump_count,
                "last_warn_at": self._last_warn_at,
                "last_dump_at": self._last_dump_at,
            }

    def _run(self):
        while True:
            with self._condition:
                if self._condition.wait_for(lambda: self._stop_requested, self._interval_s):
                    return
            if not self._probe():
                return

    def _probe(self) -> bool:
        sent_at = time.monotonic()
        done_flag = False
        completed_at = sent_at

        def complete():
            nonlocal done_flag, completed_at
            with self._condition:
                completed_at = time.monotonic()
                done_flag = True
                self._condition.notify_all()

        try:
            self._loop.call_soon_threadsafe(complete)
        except RuntimeError:
            return False

        warn_at = max(sent_at + self._warn_ms / 1000, self._next_warn_at)
        dump_at = max(sent_at + self._dump_ms / 1000, self._next_dump_at)
        while True:
            with self._condition:
                if self._stop_requested or self._loop.is_closed():
                    return False
                observed_at = completed_at if done_flag else time.monotonic()
                lag_ms = (observed_at - sent_at) * 1000
                warn = observed_at >= warn_at
                dump = observed_at >= dump_at
                if done_flag or warn or dump:
                    self._last_lag_ms = lag_ms
                    self._max_lag_ms = max(lag_ms, self._max_lag_ms)
                if warn:
                    self._warn_count += 1
                    self._last_warn_at = datetime.now(timezone.utc).isoformat()
                    self._next_warn_at = time.monotonic() + self._warn_cooldown_s
                    warn_at = math.inf
                if dump:
                    self._dump_count += 1
                    self._last_dump_at = datetime.now(timezone.utc).isoformat()
                    self._next_dump_at = time.monotonic() + self._dump_cooldown_s
                    dump_at = math.inf
                if not (warn or dump):
                    if done_flag:
                        return True
                    deadline = min(warn_at, dump_at)
                    timeout = (self._interval_s if math.isinf(deadline)
                               else max(0.0, min(self._interval_s, deadline - time.monotonic())))
                    self._condition.wait(timeout)
                    continue

            if warn:
                logger.warning("event loop stalled lag_ms=%.1f threshold_ms=%.1f", lag_ms, self._warn_ms)
            if dump:
                self._dump_traceback(lag_ms, self._last_dump_at)

    def _dump_traceback(self, lag_ms, timestamp):
        message = f"event loop stalled lag_ms={lag_ms:.1f} threshold_ms={self._dump_ms:.1f}"
        logger.error("%s", message)
        try:
            if self._dump_path is None:
                faulthandler.dump_traceback(all_threads=True)
                return
            self._dump_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self._dump_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                file.write(f"[{timestamp}] {message}\n")
                file.flush()
                faulthandler.dump_traceback(file=file, all_threads=True)
        except (OSError, RuntimeError):
            logger.exception("event loop watchdog could not write stack traces")
