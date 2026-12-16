import asyncio
from adapters.kit import EventPusher
from hypo_agent.schema import *
from .files import validate_files


class Simulator:
    def __init__(self, channels, store, http, core_url, presets, files_root):
        self.channels, self.store, self.http = channels, store, http
        self.core_url, self.presets = core_url.rstrip("/"), presets
        self.last_received, self.last_sent = {}, {}
        self.pusher = EventPusher(store, http, core_url)
        self.send_delay_s = 0
        self.files_root = files_root

    def send(self, channel, request):
        if self.store.status(channel.id, request.snd_id).state == "not_seen":
            validate_files(self.files_root, request)
        return self.store.send(channel.id, request)

    async def flush(self, channel):
        self.pusher.http = self.http
        return await self.pusher.flush(channel.id, channel.token)

    async def simulate(self, channel, body):
        dedup_key = body.dedup_key or new_id("evt")
        if not dedup_key.startswith(f"{channel.id}:"):
            dedup_key = f"{channel.id}:{dedup_key}"
        occurred_at = body.occurred_at
        if occurred_at is None and body.dedup_key is not None:
            existing = self.store.db.execute("SELECT event FROM pending WHERE channel=? AND dedup_key=?",
                                             (channel.id, dedup_key)).fetchone()
            if existing:
                occurred_at = RawEvent.model_validate_json(existing[0]).occurred_at
        raw = RawEvent(dedup_key=dedup_key, occurred_at=occurred_at or now(), seen_from=channel.seen_from,
            from_self=body.from_self if body.from_self is not None else body.sender.account == channel.self_account,
            place=body.place, sender=body.sender,
            content=body.content if body.content is not None else [RawContent(type="text", text=body.text)],
            mentions_assistant=body.mentions_assistant, mentions_owner=body.mentions_owner,
            mentions_owner_explicit=body.mentions_owner_explicit, reply_to=body.reply_to,
            passive_system=body.passive_system)
        self.store.enqueue(channel.id, raw)
        self.last_received[channel.id] = now()
        return await self.flush(channel)

    async def member_joined(self, channel, body):
        raw = RawEvent(kind="member_joined", dedup_key=f"{channel.id}:{new_id('evt')}",
            occurred_at=now(), seen_from=channel.seen_from, from_self=False,
            place=body.place, sender=Sender(account=channel.self_account, display_name="渠道报告"),
            content=[])
        self.store.enqueue(channel.id, raw)
        self.last_received[channel.id] = now()
        return await self.flush(channel)

    async def retry_loop(self):
        while True:
            for channel in self.channels:
                if channel.enabled:
                    try:
                        await self.flush(channel)
                    except AgentError:
                        pass
            await asyncio.sleep(.3)
