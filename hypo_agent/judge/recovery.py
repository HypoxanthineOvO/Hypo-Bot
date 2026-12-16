"""明确的恢复信号立即解除退避；没有信号时仍由总机探测。"""
import asyncio


class Recovery:
    def service_availability(self, available, implementation):
        recovered = available and not self._available
        self._available = available
        if recovered and implementation != "fake":
            self.signal_recovery()

    def signal_recovery(self):
        ctx = self.ctx
        if ctx.stopping.is_set() or ctx.switchboard is None or self.recovery_tasks:
            return
        batches = ctx.store.batches.list(status="waiting_judge", limit=None)
        if not batches:
            return
        with ctx.store.transaction():
            for batch in batches:
                for key in (f"retry:{batch.id}", f"judge_probes:{batch.id}:{batch.stage}"):
                    ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, "0"))
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self.resume_batches(batches))
        self.recovery_tasks.add(task)
        task.add_done_callback(self.recovery_finished)

    async def resume_batches(self, batches):
        switchboard = self.ctx.switchboard
        if switchboard.stopped:
            return
        by_place = {}
        for batch in sorted(batches, key=lambda b: (b.closed_at or b.opened_at, b.id)):
            by_place.setdefault(batch.place_key, batch)
        tasks = set()
        for place, batch in by_place.items():
            task = switchboard.tasks.get(place)
            if task is None or task.done():
                if task is not None and not task.cancelled() and (error := task.exception()) is not None:
                    self.ctx.log(batch.id, "B4", "error", "分流任务失败，稍后重试",
                                 outcome="failed", detail={"type": type(error).__name__, "task": place})
                # The normal place drain enforces per-place ordering and retry gates.
                # Register it once without rerunning the full task cleanup for each place.
                task = asyncio.create_task(switchboard.drain(place))
                switchboard.tasks[place] = task
            tasks.add(task)
        if tasks:
            await asyncio.wait(tasks)

    def recovery_finished(self, task):
        self.recovery_tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            self.ctx.log("system", "B2", "error", "恢复后的补判调度未完成，后台将继续重试",
                         outcome="failed")

    async def stop(self):
        tasks = list(self.recovery_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.recovery_tasks.clear()
