"""有限次重试记账，进入等待后的可用性探测静默退避。"""
import asyncio
from zlib import crc32
from hypo_agent.schema import Route
from .state import batch_tags, load, save
from .route_detail import routing_detail


def schedule(ctx, batch, delay):
    save(ctx, f"retry:{batch.id}", ctx.now().timestamp() + delay)


def circuit_cooldown(ctx, cfg):
    if cfg.judges.implementation == "fake":
        return 0
    remaining = getattr(ctx.judge, "cooldown_remaining", None)
    return remaining() if remaining is not None else 0


async def retry_judge(ctx, batch, error, cfg):
    if batch.status == "waiting_judge" or circuit_cooldown(ctx, cfg):
        return False
    stage = batch.stage
    key = f"judge_attempts:{batch.id}:{stage}"
    attempt = load(ctx, key, 0) + 1
    with ctx.store.transaction():
        save(ctx, key, attempt)
        ctx.store.batches.put(batch)
    if error.retryable and attempt <= cfg.runtime.retries:
        delay = error.retry_after_s or cfg.runtime.retry_interval_s * 2 ** (attempt - 1)
        await asyncio.sleep(delay)
        return True
    return False


async def unavailable(ctx, batch, error, cfg, *, retried=False):
    stage = batch.stage
    retry_after = max(error.retry_after_s or 0, circuit_cooldown(ctx, cfg))
    if batch.status == "waiting_judge":
        key = f"judge_probes:{batch.id}:{stage}"
        probes = load(ctx, key, 0) + 1
        delay = min(300, max(5, cfg.runtime.retry_interval_s) * 2 ** min(probes, 6))
        jitter = crc32(f"{batch.id}:{stage}:{probes}".encode()) / (2 ** 32) * min(3, delay * .05)
        delay = max(min(300 - jitter, delay + jitter), retry_after)
        with ctx.store.transaction():
            save(ctx, key, probes)
            schedule(ctx, batch, delay)
            ctx.store.batches.put(batch)
        return False
    if not retried and await retry_judge(ctx, batch, error, cfg):
        return True
    if batch.tags is None:
        batch.tags = batch_tags(ctx, batch)
    batch.tags.route = Route(action="hold", reason="判断器不可用，等待补判")
    batch.status = "waiting_judge"
    with ctx.store.transaction():
        save(ctx, f"judge_probes:{batch.id}:{stage}", 0)
        schedule(ctx, batch, max(1, cfg.runtime.retry_interval_s, retry_after))
        event = ctx.store.events.require(batch.event_ids[-1])
        detail = routing_detail(ctx, batch, event, cfg)
        ctx.store.batches.put(batch, ctx.entry(batch.id, "B4", "route",
            "判断器不可用，这批先等着，恢复后补判", outcome="failed", config_version=batch.config_version,
            detail=detail.model_dump(mode="json")))
    return False
