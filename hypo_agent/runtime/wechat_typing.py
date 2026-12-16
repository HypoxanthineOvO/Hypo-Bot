"""私聊回复期间异步更新微信状态，同一会话的重叠回合共享状态。"""
import asyncio
from contextlib import contextmanager
import logging

log = logging.getLogger(__name__)


def _destination(ctx, delivery):
    if delivery.expect != "reply" or not delivery.reply_place:
        return None
    channel_id, _, place = delivery.reply_place.partition(":")
    if not place or place.endswith("@chatroom"):
        return None
    if not any(event.kind == "message" and not event.passive_system and not event.from_self
               and event.channel_id == channel_id and event.place and event.place.kind == "direct"
               and event.place.id == place for event in delivery.events):
        return None
    channel = next((c for c in ctx.config.current.channels.channels
                    if c.enabled and c.kind == "real" and c.id == channel_id and c.seen_from == "assistant"), None)
    if channel and ctx.tools.wechat.attachment_adapter(channel, ctx) == "wechat" and not ctx.gate.dry_run(dlv_id=delivery.id):
        return channel, place


def _schedule(runtime, destination, active):
    channel, place = destination
    key = (channel.id, place)
    tasks = runtime.typing_tasks
    previous = tasks.get(key)

    async def update():
        try:
            if previous:
                await previous
            await runtime.ctx.tools.wechat.update_typing(runtime.ctx, channel, place, active)
        except Exception as exc:
            log.debug("微信输入状态更新失败 %s", type(exc).__name__)
        finally:
            if tasks.get(key) is asyncio.current_task():
                tasks.pop(key)

    tasks[key] = asyncio.create_task(update())


@contextmanager
def typing_turn(runtime, delivery):
    destination = None
    try:
        destination = _destination(runtime.ctx, delivery)
        if destination:
            counts = runtime.typing_turns
            key = delivery.reply_place
            if key not in counts:
                _schedule(runtime, destination, True)
            counts[key] = counts.get(key, 0) + 1
    except Exception as exc:
        destination = None
        log.debug("微信输入状态启动失败 %s", type(exc).__name__)
    try:
        yield
    finally:
        if destination:
            counts[key] -= 1
            if not counts[key]:
                del counts[key]
                _schedule(runtime, destination, False)
