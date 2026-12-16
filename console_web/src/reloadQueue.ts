// The latest reload replaces any queued reload. Each running request can publish
// its result before the queued request starts.
export function createReloadQueue() {
  let running = false;
  let pendingReload: (() => Promise<void>) | undefined;

  async function reload(run: () => Promise<void>): Promise<void> {
    if (running) {
      pendingReload = run;
      return;
    }
    running = true;
    try {
      await run();
    } finally {
      running = false;
      const next = pendingReload;
      pendingReload = undefined;
      if (next) void reload(next);
    }
  }

  return reload;
}
