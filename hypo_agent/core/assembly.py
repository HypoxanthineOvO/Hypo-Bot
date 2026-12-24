import asyncio
import importlib
import logging
import httpcore
from httpcore._async.connection_pool import AsyncShieldCancellation
from httpcore._async.http_proxy import AsyncForwardHTTPConnection, AsyncTunnelHTTPConnection
import httpx
from hypo_agent.store import Store
from hypo_agent.config import ConfigManager
from .context import Context
from .seed import import_seed

log = logging.getLogger(__name__)

MODULES = ("nodes", "judge", "archive", "capability", "stickers", "outbound", "gate",
           "tools", "runtime", "switchboard", "inbox", "duty", "console")


class _ClosingTunnelConnection(AsyncTunnelHTTPConnection):
    """Work around httpcore 1.0.9 leaking proxy tunnel slots on early cancel or start_tls failure."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._aborted = False

    async def handle_async_request(self, request):
        try:
            return await super().handle_async_request(request)
        except BaseException:
            if not self._connected:
                self._aborted = True
                with AsyncShieldCancellation():
                    await self._connection.aclose()
            raise

    def is_closed(self) -> bool:
        return self._aborted or super().is_closed()


def _patch_proxy_pool(pool):
    if not isinstance(pool, httpcore.AsyncHTTPProxy):
        return

    def _create_connection(origin):
        if origin.scheme == b"http":
            return AsyncForwardHTTPConnection(
                proxy_origin=pool._proxy_url.origin,
                proxy_headers=pool._proxy_headers,
                remote_origin=origin,
                keepalive_expiry=pool._keepalive_expiry,
                network_backend=pool._network_backend,
                proxy_ssl_context=pool._proxy_ssl_context,
            )
        return _ClosingTunnelConnection(
            proxy_origin=pool._proxy_url.origin,
            proxy_headers=pool._proxy_headers,
            remote_origin=origin,
            ssl_context=pool._ssl_context,
            proxy_ssl_context=pool._proxy_ssl_context,
            keepalive_expiry=pool._keepalive_expiry,
            http1=pool._http1,
            http2=pool._http2,
            network_backend=pool._network_backend,
        )

    pool.create_connection = _create_connection


def build_http_client(**kwargs) -> httpx.AsyncClient:
    client = httpx.AsyncClient(**kwargs)
    seen = set()
    for transport in (client._transport, *client._mounts.values()):
        if transport is None or id(transport) in seen:
            continue
        seen.add(id(transport))
        _patch_proxy_pool(getattr(transport, "_pool", None))
    return client


def _write_journal(store, entry):
    store.journal.put(entry)


def assemble(config_dir, data_dir):
    store = Store(data_dir)
    try:
        config = ConfigManager(config_dir, store)
        ctx = Context(store, config, build_http_client(timeout=10),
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
