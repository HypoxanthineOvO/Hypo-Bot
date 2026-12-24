import asyncio
from collections import defaultdict
from hypo_agent.realtime import greeting, pending_ask, superseded
from .batching import Batching
from .failover import ChannelFailover
from .processing import followup_owner_reply, run_batch
from .state import identify, load, save
from .tagging import speaker_display
from .routing import behavior_formal
from .unjudged import needs_immediate_route

PENDING = ("closed", "waiting_judge")


def order(batch):
    return batch.closed_at or batch.opened_at, batch.id


class Switchboard(Batching):
    def __init__(self, ctx):
        super().__init__(ctx)
        self.tasks = {}
        self.active = set()
        self.active_tasks = {}
        self.stopped = False
        self._priority_state = None
        self._priority = {}
        self.failover = ChannelFailover(ctx)

    def report_primary_failure(self, channel_id: str, code: str, *, detail: str = "") -> None:
        self.failover.report_primary_failure(channel_id, code, detail=detail)

    def report_primary_status(self, channel_id: str, status: str, *, detail: str = "") -> None:
        self.failover.report_primary_status(channel_id, status, detail=detail)

    def behavior_formal(self, person):
        return behavior_formal(person, self.ctx.config.current.routing.followup)

    def identify(self, event, *, fast=True):
        return identify(self.ctx, event, fast=fast)

    def speaker_display(self, event):
        """Resolve a safe display name for notices without updating group pairings."""
        person, _, _ = self.identify(event)
        return speaker_display(event, person)

    def behavior_conversation(self, place):
        return self.paired_behavior_place(place) or place

    def paired_behavior_place(self, place):
        return self.ctx.inbox.paired_owner_place(place) if self.ctx.inbox else None

    def cancel_superseded(self, batch_ids):
        current = asyncio.current_task()
        for batch_id in batch_ids:
            task = self.active_tasks.get(batch_id)
            if task and task is not current and not task.done():
                task.cancel()

    async def start(self):
        self.stopped = False
        self.failover.start()

    async def tick(self):
        self.failover.sync_background()
        return await super().tick()

    def followup_owner_reply(self, trace_id):
        return followup_owner_reply(self.ctx, trace_id)

    async def stop(self):
        self.stopped = True
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.failover.stop()
        self.tasks.clear()
        self._priority.clear()

    def immediate(self, batch):
        return self._immediate(batch, *self._refresh_priority())

    def _refresh_priority(self):
        cfg = self.ctx.config.current
        available = self.ctx.judge.available
        allow_owner_direct = cfg.routing.unjudged_owner_direct
        # Pairing, identity and reply routing can change as new events arrive. Capture
        # their revision once for the entire scheduler pass.
        state = (self.ctx.store.cache_revision(), available, allow_owner_direct, self.ctx.config.version,
                 tuple(cfg.gate.owner_private_places),
                 tuple((c.id, c.enabled, c.seen_from, c.self_account) for c in cfg.channels.channels))
        if self._priority_state != state:
            self._priority.clear()
            self._priority_state = state
        return available, allow_owner_direct

    def _immediate(self, batch, available, allow_owner_direct):
        ids = tuple(batch.event_ids)
        cached = self._priority.get(batch.id)
        if cached is not None and cached[0] == ids:
            return cached[1]
        last = self.ctx.store.events.require(ids[-1])
        _, from_owner, to_assistant = identify(self.ctx, last, fast=True)
        result = from_owner and to_assistant
        if not result and len(ids) == 1 and greeting(last):
            # This probe only affects scheduling. The fast route repeats the full check after B1.
            if not pending_ask(self.ctx, batch.place_key, from_owner):
                return True
        if not result and not available:
            events = [last, *(self.ctx.store.events.require(id) for id in ids[:-1])]
            if self.ctx.is_owner_place(batch.place_key) and any(
                e.kind == "message" and identify(self.ctx, e, fast=True)[1] for e in events
            ):
                result = True
            else:
                result = needs_immediate_route(events, allow_owner_direct=allow_owner_direct)
        self._priority[batch.id] = ids, result
        return result

    def retry_in(self, batch, now):
        return max(0, load(self.ctx, f"retry:{batch.id}", 0) - now)

    def ready_batches(self):
        for (key,) in self.ctx.store.db.execute("SELECT key FROM meta WHERE key GLOB 'mention_upgrade:*'").fetchall():
            batch_id = key.removeprefix("mention_upgrade:")
            if batch_id not in self.active:
                self.apply_mention_upgrade(self.ctx.store.batches.require(batch_id))
        queues = defaultdict(list)
        pending = set()
        for batch in self.ctx.store.batches.list(status_in=PENDING, limit=None):
            queues[batch.place_key].append(batch)
            pending.add(batch.id)
        priority = self._refresh_priority()
        for id in self._priority.keys() - pending:
            self._priority.pop(id)
        now = self.ctx.now().timestamp()
        ready, delays = [], []
        for key, queue in queues.items():
            head, *later = sorted(queue, key=order)
            cooling = self.retry_in(head, now)
            if cooling:
                delays.append(cooling)
            task = self.tasks.get(key)
            running = task is not None and not task.done()
            if not cooling and not running and head.id not in self.active:
                ready.append(head)
            candidates = [head, *later] if running or cooling else later
            ready.extend(batch for batch in candidates if batch.id not in self.active
                         and f"owner:{batch.id}" not in self.tasks
                         and not self.retry_in(batch, now) and self._immediate(batch, *priority))
        return sorted(ready, key=order), min(delays, default=None)

    async def process(self, batch):
        if self.stopped:
            return
        for key, done in list(self.tasks.items()):
            if done.done():
                self.tasks.pop(key)
                if not done.cancelled() and (error := done.exception()) is not None:
                    trace = key.removeprefix("owner:") if key.startswith("owner:") else (
                        batch.id if key == batch.place_key else "system")
                    self.ctx.log(trace, "B4", "error", "分流任务失败，稍后重试",
                                 outcome="failed", detail={"type": type(error).__name__, "task": key})
        if self.retry_in(batch, self.ctx.now().timestamp()):
            return
        task = self.tasks.get(batch.place_key)
        if task:
            owner_key = f"owner:{batch.id}"
            if batch.id not in self.active and owner_key not in self.tasks and self.immediate(batch):
                self.tasks[owner_key] = asyncio.create_task(self.run_one(batch))
            return
        self.tasks[batch.place_key] = asyncio.create_task(self.drain(batch.place_key))

    async def drain(self, key):
        while not self.stopped:
            batches = sorted(self.ctx.store.batches.list(place_key=key,
                status_in=PENDING, limit=None), key=order)
            if not batches:
                return
            batch = batches[0]
            now = self.ctx.now().timestamp()
            if self.retry_in(batch, now):
                # 不等补判的消息不能被同场所的普通待补判批次挡住。
                priority = self._refresh_priority()
                batch = next((b for b in batches[1:] if b.id not in self.active
                              and not self.retry_in(b, now) and self._immediate(b, *priority)), None)
                if batch is None:
                    return
            if batch.id in self.active:
                return
            await self.run_one(batch)
            if self.ctx.store.batches.require(batch.id).status == "waiting_judge":
                return

    async def run_one(self, batch):
        if batch.id in self.active:
            return
        batch = self.apply_mention_upgrade(batch)
        self.active.add(batch.id)
        self.active_tasks[batch.id] = asyncio.current_task()
        try:
            await run_batch(self.ctx, batch)
        finally:
            self.active.discard(batch.id)
            self.active_tasks.pop(batch.id, None)
            self.apply_mention_upgrade(self.ctx.store.batches.require(batch.id))

    def upgrade_mention(self, event):
        store = self.ctx.store
        batch = store.batches.require(event.bat_id)
        if store.deliveries.list(trace_id=batch.id, limit=1):
            return
        save(self.ctx, f"mention_upgrade:{batch.id}", event.id)
        if batch.id not in self.active:
            self.apply_mention_upgrade(batch)

    def apply_mention_upgrade(self, batch):
        ctx = self.ctx
        key = f"mention_upgrade:{batch.id}"
        if not (evt_id := load(ctx, key)):
            return batch
        with ctx.store.transaction():
            ctx.store.db.execute("DELETE FROM meta WHERE key=?", (key,))
            if (superseded(ctx, batch.id) or batch.status in ("routed", "failed") or ctx.store.deliveries.list(trace_id=batch.id, limit=1)
                    or (batch.status == "done" and (not batch.tags or batch.tags.route.action != "record_only"))):
                return batch
            if batch.status == "open":
                self.close(batch, "mention")
            batch.event_ids = [item for item in batch.event_ids if item != evt_id] + [evt_id]
            ctx.store.db.execute("DELETE FROM meta WHERE key=?", (f"paired_duplicates:{batch.id}",))
            batch.status, batch.stage, batch.tags, batch.last_error = "closed", None, None, None
            save(ctx, f"retry:{batch.id}", 0)
            self._priority.pop(batch.id, None)
            ctx.store.batches.put(batch)
        return batch


def build(ctx):
    return Switchboard(ctx)
