from hypo_agent.schema import SYSTEM_MODULE_ID


def record_startup(ctx):
    previous = ctx.store.db.execute("SELECT value FROM meta WHERE key='core_started'").fetchone()
    summary = ("核心程序已启动，接着处理上次没做完的事" if previous else
               "核心程序首次启动")
    with ctx.store.transaction():
        ctx.log("system", SYSTEM_MODULE_ID, "accept", summary)
        ctx.store.db.execute("INSERT INTO meta(key,value) VALUES('core_started',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (ctx.now().isoformat(),))
