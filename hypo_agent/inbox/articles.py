"""消息提交后按链接合并后台读取，失败不影响原消息。"""
import asyncio
import logging

from hypo_agent.archive import articles

log = logging.getLogger(__name__)


class ArticleCapture:
    def __init__(self, ctx):
        self.ctx = ctx
        self.tasks = {}

    def schedule(self, channel, event):
        if (not channel or channel.kind != "real" or channel.seen_from != "assistant"
                or event.from_self or event.kind != "message"):
            return
        url = articles.article_url(event)
        if not url or (event.passive_system and not (
                event.reply_to and event.dedup_key.startswith(f"{channel.id}:message-update:"))):
            return
        key = channel.id, articles.identifier(url)
        if key in self.tasks and not self.tasks[key][0].done():
            self.tasks[key][1].append(event)
            return
        pending = [event]
        task = asyncio.create_task(self.capture(channel, url, pending))
        self.tasks[key] = task, pending

        def discard(done):
            if self.tasks[key][0] is done:
                del self.tasks[key]

        task.add_done_callback(discard)

    async def capture(self, channel, url, pending):
        from hypo_agent.shared.channels import attachment_adapter
        from hypo_agent.shared.wechat_article import fetch_wechat_article

        for event in pending:
            try:
                if attachment_adapter(channel, self.ctx) != "wechat":
                    return
                mid = event.reply_to if event.passive_system else event.dedup_key.partition(":")[2]
                data = None
                if not self.ctx.store.objects.get(articles.identifier(url)):
                    result = await fetch_wechat_article(self.ctx, channel, mid, None, event.place.id, [])
                    data = result.data
                    if not data["markdown"].strip():
                        log.debug("公众号正文为空 evt=%s", event.id)
                        continue
                await self.ctx.store.wait_for_write_idle()
                articles.save(self.ctx, event, mid, url, data)
            except Exception as exc:
                log.warning("公众号归档失败 evt=%s error=%s", event.id, type(exc).__name__)

    async def stop(self):
        tasks = [task for task, _ in self.tasks.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
