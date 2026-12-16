import asyncio
import importlib
import logging
import httpx
from hypo_agent.store import Store
from hypo_agent.config import ConfigManager
from .context import Context
from .seed import import_seed

log = logging.getLogger(__name__)

MODULES = ("nodes", "judge", "archive", "capability", "stickers", "outbound", "gate",
           "tools", "runtime", "switchboard", "inbox", "duty", "console")


def _write_journal(store, entry):
    store.journal.put(entry)


def assemble(config_dir, data_dir):
    store = Store(data_dir)
    try:
        config = ConfigManager(config_dir, store)
        ctx = Context(store, config, httpx.AsyncClient(timeout=10),
                      loopback_http=httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=3.0), trust_env=False))
        import_seed(ctx)
        for name in MODULES:
            module = importlib.import_module(f"hypo_agent.{name}").build(ctx)
            setattr(ctx, name, module)
            ctx.modules.append(module)
        ctx.behavior = importlib.import_module("hypo_agent.behavior").build(ctx)
        return ctx
    except BaseException:
        store.close()
        raise


async def worker(ctx):
    while not ctx.stopping.is_set():
        delay = .05
        try:
            has_open = await ctx.switchboard.tick()
            ready, retry_in = ctx.switchboard.ready_batches()
            for batch in ready:
                await ctx.switchboard.process(batch)
            if not ready:
                if retry_in is not None:
                    delay = min(1, max(.05, retry_in))
                elif not has_open:
                    delay = .2
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("核心后台任务异常")
            entry = ctx.entry("system", "core", "error", "后台处理失败，稍后重试",
                              outcome="failed", detail={"type": type(exc).__name__, "message": str(exc)})
            await ctx.store.run_write(_write_journal, entry)
        try:
            await asyncio.wait_for(ctx.stopping.wait(), timeout=delay)
        except TimeoutError:
            pass


async def duty_loop(ctx):
    while not ctx.stopping.is_set():
        try:
            await ctx.duty.run_once()
        except Exception as exc:
            log.exception("核心后台任务异常")
            ctx.log("system", "core", "error", "值班任务执行失败，稍后重试",
                    outcome="failed", detail={"type": type(exc).__name__})
        try:
            await asyncio.wait_for(ctx.stopping.wait(), timeout=30)
        except TimeoutError:
            pass
